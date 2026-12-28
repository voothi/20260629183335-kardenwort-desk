from kardenwort_state_runtime import (OperationConfiguration, operation_preferences,
                                      operation_configuration, preference_operation)
import kardenwort_progressive_completion as progressive
import configparser
import copy
import math
import sys
from collections import deque
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from enum import Enum
import sqlite3
import kardenwort_desk as _desk_module
import kardenwort_enrichment as _enrichment_core
import kardenwort_secrets as _secrets_store
from kardenwort_db import (
    QueryExecutionError,
    QuerySecurityError,
    parse_extra_fields_strict,
)
from kardenwort_admin_contracts import (
    ADMIN_MEMBERSHIP_HEADER,
    AdminContractError,
    AdminMembershipPrecondition,
    BatchScope,
    decode_batch_scope,
    parse_admin_membership_token,
)
import kardenwort_bundle_contracts as bundle_contracts
import kardenwort_export_publication as export_publication
import kardenwort_tsv_contracts as tsv_contracts
from kardenwort_translation_validation import sanitize_translation_value
import kardenwort_reword as reword
from kardenwort_client_views import ClientViewConflict
from kardenwort_state_http import STATE_ROUTES, dispatch_state, set_language
from kardenwort_sqlite_preferences import PreferenceConflict
from kardenwort_state_runtime import project_preferences, refresh_preferences, preference_store
from kardenwort_audio import AudioError
from kardenwort_audio_runtime import execute_audio
from kardenwort_controller_lifetime import ControllerHTTPServer, run_cleanup, stop_owned_process
from kardenwort_controller_routes import (
    ROUTE_ALLOWED_METHODS,
    SESSION_TSV_RE,
    WORKER_STATUS_RE,
    allowed_methods_for_path,
    resolve_route,
)
from kardenwort_delivery import format_http_host, normalize_loopback_connect_host
import os
import re
import inspect
import json
import time
from kardenwort_save_receipts import SaveReceipt, SaveReceiptError
import queue
import logging
import threading
import traceback
import subprocess
import webbrowser
import urllib.parse
import urllib.request
import urllib.error
import ipaddress
import concurrent.futures
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Callable, Dict, Any, List, Mapping, Optional, Sequence, Set, Tuple
from http.server import BaseHTTPRequestHandler
from b64util import encode

# Import core business logic primitives from kardenwort_desk
from kardenwort_translation_validation import (
    is_stored_translation_failure,
    is_unfinished_translation,
    is_valid_source_translation_output,
)
from kardenwort_desk import (
    load_config,
    resolve_ui_config,
    load_kardenwort_config,
    load_classification_dictionaries_for_language,
    resolve_results_dir,
    load_anki_mapping,
    get_role_fields,
    resolve_selected_column,
    load_tsv_rows,
    save_tsv_rows_safely,
    compute_content_fingerprint,
    canonical_sqlite_fingerprint,
    check_coordination_busy,
    core_lookup,
    core_export,
    core_edit_save,
    resolve_reword_request,
    reword_descriptors,
    reword_scratch_rows,
    align_sqlite_row_word_ids,
    capture_sqlite_reword_owners,
    sanitize_bracketed_field,
    enrich_reword_tsv,
    checked_provider_rows,
    reword_query_occurrences,
    reword_query_provenances,
    reword_query_word_ids,
    _shared_word_str_pairs,
    _word_occurrence_map_key,
    commit_reword_sqlite,
    commit_reword_tsv,
    query_intellifiller_server,
    translate_lemmas_fast_path,
    translate_source_text,
    resolve_provider_chain,
    run_headless_intellifiller,
    StructuredError,
    ErrorCode,
    generate_unique_zid,
    find_working_tsv,
    generate_slug,
    get_storage_adapter,
    SqliteStorageAdapter,
    storage_backend_setting,
    parse_tsv_to_bundle,
    render_lookup_html,
    render_verify_language_html,
    run_render_flow,
    verify_language,
    synthesize_project_materials,
    aggregate_project_materials,
    safe_write_update_js,
    get_session_active_providers,
    register_failover_callback,
    unregister_failover_callback,
    record_session_active_provider,
    record_provider_failover,
    OFFLINE_TRANSLATION_PROVIDERS,
    is_network_online_multi,
    is_provider_cooled_down,
    format_translated_html,
    format_update_rows_dict,
    find_wordfill_match,
    is_blended_wordfill_match_for_single_occurrence,
    reject_undetermined_language,
    apply_wordfill_to_rows,
    resolve_wordfill_config,
    sort_session_data_rows,
    resolve_translations,
    SEC_SETTINGS,
    SEC_LANGUAGES,
    SEC_PIPELINE,
    SEC_TRIGGERS,
    SEC_SERVICES,
    SEC_TRANSLATION,
    SEC_TIMEOUTS,
    SEC_CLASSIFICATION,
    spawn_ahk,
)

import kardenwort_admin_contracts as admin_contracts
import kardenwort_lemma_routing as lemma_routing
import kardenwort_provider_diagnostics as provider_diagnostics

logger = logging.getLogger("kardenwort.desk.controller")


@contextmanager
def committed_delivery(session_zid, fingerprint):
    try:
        yield
    except Exception as exc:
        raise StructuredError(ErrorCode.DESK_FAILED, 'Committed state could not be synchronized', details={
            'committed': True, 'session_zid': session_zid, 'fingerprint': fingerprint,
            'recovery_url': f'/session/status?zid={session_zid}&committed=1',
        }) from exc


def format_storage_update_rows(adapter, zid, rows, headers, roles, provenances):
    """Use stored occurrence facts only when the read model carries their identity."""
    metadata = {}
    token_col = (roles or {}).get('token_order', 'TokenOrder')
    if (getattr(adapter, 'backend_name', '') == 'sqlite' and Path(adapter.db.db_path).is_file()
            and (token_col in headers or 'TokenOrder' in headers)
            and (roles or {}).get('sentence_index', 'SentenceSourceIndex') in headers):
        metadata = dict(row_occurrences=reword_query_occurrences(adapter, zid),
                        occurrence_provenances=reword_query_provenances(adapter, zid),
                        occurrence_word_ids=reword_query_word_ids(adapter, zid))
    return format_update_rows_dict(rows, headers, roles, row_provenances=provenances, **metadata)


def recovery_storage_rows(arbiter, adapter, zid, memo):
    if adapter.backend_name == 'sqlite':
        restored = adapter.restore_session(zid)
        headers, rows = reword.restored_manifest_rows(restored)
        return restored, headers, rows
    directory = resolve_results_dir(arbiter.resolved_paths, arbiter.config)
    path = memo.get('tsv_path') or find_working_tsv(directory, zid, storage_adapter=adapter)
    if not path:
        raise StructuredError(ErrorCode.NOT_FOUND, 'Committed recovery storage is unavailable')
    with adapter.file_lock(Path(path)):
        _, headers, rows = adapter.load_tsv_rows(Path(path))
    return dict(headers=headers, data_rows=rows), headers, rows


def recovery_row_order(rows, headers, roles, memo):
    sentence = roles.get('sentence_index', 'SentenceSourceIndex')
    token_col = 'TokenOrder' if 'TokenOrder' in headers else ('token_order' if 'token_order' in headers else None)
    if sentence not in headers or token_col is None:
        return rows
    lemma = roles.get('lemma')
    keys = reword.row_keys(rows, headers, sentence, lemma_field=lemma)
    memo_headers = memo.get('headers') or ()
    if not memo.get('data_rows') or sentence not in memo_headers or token_col not in memo_headers:
        return rows
    original = reword.row_keys(memo['data_rows'], memo_headers, sentence, lemma_field=lemma)
    rank = {key: index for index, key in enumerate(original)}
    return [row for key, row in sorted(zip(keys, rows), key=lambda pair: rank.get(pair[0], len(rank)))]


def _word_ids_metadata_map(words: Sequence[Mapping[str, Any]], shared: Set[Tuple[str, str]]) -> Dict[Any, int]:
    return {
        _word_occurrence_map_key(word, shared): int(word['id'])
        for word in words
        if type(word.get('id')) is int and word['id'] >= 1
    }


def restored_occurrence_metadata(restored):
    """Project occurrence facts without reading outside the restored transaction."""
    words = restored.get('words', [])
    shared = _shared_word_str_pairs(words)
    occurrences = {
        _word_occurrence_map_key(word, shared): parse_extra_fields_strict(
            word.get('extra_fields'),
            record_label=f"word_id={word.get('id', '?')}",
        ).get('occurrence_data', {})
        for word in words
    }
    provenances = {_word_occurrence_map_key(word, shared):
        word.get('word_provenance', '') for word in words}
    return dict(
        row_occurrences=occurrences,
        occurrence_provenances=provenances,
        occurrence_word_ids=_word_ids_metadata_map(words, shared),
    )


def recovery_update_rows(restored, rows, headers, roles):
    """Project rows and occurrence facts from the same restored storage bundle."""
    return format_update_rows_dict(rows, headers, roles, **restored_occurrence_metadata(restored))


def progressive_delivery_failure(error, session_zid, fingerprint, committed):
    failure = StructuredError(ErrorCode.DESK_FAILED, 'Progressive terminal update could not be delivered',
        details=dict(committed=committed, session_zid=session_zid, fingerprint=fingerprint,
                     recovery_url=f'/session/status?zid={session_zid}&committed=1'))
    failure.__cause__ = error
    return failure


def _flatten_finalization_errors(errors):
    flattened = []
    for error in errors:
        if isinstance(error, BaseExceptionGroup):
            flattened.extend(_flatten_finalization_errors(error.exceptions))
        elif error is not None:
            flattened.append(error)
    return flattened


def raise_progressive_finalization_errors(*errors):
    flat = _flatten_finalization_errors(errors)
    if len(flat) == 1:
        raise flat[0]
    if flat:
        raise BaseExceptionGroup('Progressive finalization failed', flat)


def _sentence_writer_target(adapter):
    inner = getattr(adapter, 'adapter', None)
    if inner is not None and hasattr(inner, 'update_sentence_translation'):
        return inner.update_sentence_translation
    return adapter.update_sentence_translation


def _supports_keyword_arg(callable_obj, name: str) -> bool:
    try:
        sig = inspect.signature(callable_obj)
    except (TypeError, ValueError):
        return False
    return name in sig.parameters or any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values()
    )


def _sentence_write_kwargs(target, target_field, zid, provenance):
    kwargs = {}
    if target_field != 'sentence_destination' or _supports_keyword_arg(target, 'target_field'):
        kwargs['target_field'] = target_field
    if _supports_keyword_arg(target, 'zid'):
        kwargs['zid'] = zid
    if provenance is not None and _supports_keyword_arg(target, 'provenance'):
        kwargs['provenance'] = provenance
    return kwargs


def _persist_sentence_field(adapter, session_zid, sentence_index, text, *, target_field, zid, provenance):
    kwargs = _sentence_write_kwargs(_sentence_writer_target(adapter), target_field, zid, provenance)
    if adapter.update_sentence_translation(session_zid, sentence_index, text, **kwargs) is False:
        raise RuntimeError(f'Sentence {sentence_index} ({target_field}) was not updated in storage')


def _sqlite_session_active(adapter, session_zid) -> bool:
    if not hasattr(adapter, 'db'):
        return True
    with adapter.db.get_connection(read_only=True) as conn:
        row = conn.execute('SELECT 1 FROM sessions WHERE zid = ? AND deleted_at IS NULL', (session_zid,)).fetchone()
    return row is not None


def _try_persist_sentence(adapter, session_zid, s_idx, text, target_field, req_zid, provenance, failures):
    try:
        _persist_sentence_field(
            adapter, session_zid, s_idx, text, target_field=target_field, zid=req_zid, provenance=provenance
        )
        return True
    except Exception as exc:
        logger.warning(f'Sentence {s_idx} ({target_field}) persistence failed for {session_zid}: {exc}')
        failures.append((s_idx, target_field, exc))
        return False


def _sentence_persistence_error(failures):
    _, first_field, first_exc = failures[0]
    failed_indices = sorted({idx for idx, _, _ in failures})
    err = progressive.sentence_stage_error(
        first_exc,
        provider='storage',
        failed_sentences=failed_indices,
        code='ERR_SENTENCE_PERSISTENCE_FAILED',
    )
    err['details']['failed_field'] = first_field
    err['details']['failed_writes'] = [
        {'sentence_index': idx, 'field': field, 'message': str(exc)}
        for idx, field, exc in failures
    ]
    return err


def _persist_sentence_entry(adapter, session_zid, raw_key, s_idx, trans, padded, req_zid, provenance, committed, failures):
    if _try_persist_sentence(adapter, session_zid, s_idx, trans, 'sentence_destination', req_zid, provenance, failures):
        committed.add(s_idx)
    padded_trans = progressive.padded_value(padded, raw_key)
    if padded_trans:
        _try_persist_sentence(adapter, session_zid, s_idx, padded_trans, 'sentence_destination2', req_zid, provenance, failures)


def _persist_sqlite_sentences(adapter, session_zid, raw_translations, provenance, req_zid):
    entries = progressive.sentence_entries(raw_translations)
    if not entries:
        return set(), None
    if not _sqlite_session_active(adapter, session_zid):
        raise StructuredError(ErrorCode.NOT_FOUND, f'Session {session_zid} was deleted before sentence commit')
    padded = raw_translations.get('PADDED') if isinstance(raw_translations, dict) else None
    committed, failures = set(), []
    for raw_key, s_idx, trans in entries:
        _persist_sentence_entry(adapter, session_zid, raw_key, s_idx, trans, padded, req_zid, provenance, committed, failures)
    return committed, (_sentence_persistence_error(failures) if failures else None)


def _session_cache_revision(session):
    if session is None:
        return None
    rows = session.get('data_rows')
    headers = session.get('headers')
    return (
        id(session),
        tuple(tuple(r) for r in rows) if rows is not None else None,
        session.get('fingerprint'),
        session.get('translatedText'),
        session.get('sentence_translation'),
        tuple(headers) if headers is not None else None,
    )


def _bump_arbiter_revision_locked(arbiter, zid):
    bump = getattr(arbiter, '_bump_session_revision_locked', None)
    if bump is not None:
        bump(zid)


def _evict_arbiter_session_locked(arbiter, zid):
    evict = getattr(arbiter, '_evict_session_locked', None)
    if evict is not None:
        evict(zid)
    else:
        arbiter.sessions.pop(zid, None)


def _is_restored_rows_dict(candidate) -> bool:
    return isinstance(candidate, dict) and isinstance(candidate.get('data_rows'), list)


def _restore_sqlite_session_for_fingerprint(adapter, session_zid):
    if not hasattr(adapter, 'restore_session'):
        return None
    try:
        return adapter.restore_session(session_zid)
    except StructuredError as err:
        if err.error_code != ErrorCode.NOT_FOUND:
            raise
        return None


def _session_fingerprint(adapter, session_zid, rows, headers=None, role_fields=None, *, restored=None) -> str:
    if getattr(adapter, 'backend_name', '') != 'sqlite':
        return compute_content_fingerprint(rows)
    if _is_restored_rows_dict(restored):
        return canonical_sqlite_fingerprint(restored)
    fresh = _restore_sqlite_session_for_fingerprint(adapter, session_zid)
    if _is_restored_rows_dict(fresh):
        return canonical_sqlite_fingerprint(fresh)
    return canonical_sqlite_fingerprint(rows, headers=headers, role_fields=role_fields)


def _recovery_worker_finished(arbiter, zid, restored):
    session_row = restored.get('session') if isinstance(restored, dict) else None
    if not isinstance(session_row, dict) or session_row.get('worker_status') != 'finished':
        return False
    eq = getattr(arbiter, 'enrichment_queue', None)
    active = getattr(eq, '_active_progressive_sessions', None)
    lock = getattr(eq, '_lock', None)
    if lock is not None and active is not None:
        with lock:
            return zid not in active
    return True if active is None else (zid not in active)


def _apply_committed_recovery_metadata(snapshot, arbiter, zid, restored, memo):
    sents = restored.get('sentences') or []
    text_prov = progressive.text_provenance(
        sents,
        memo.get('text_provenance') or memo.get('textProvenance'),
    )
    if text_prov:
        snapshot['text_provenance'] = text_prov
        snapshot['textProvenance'] = text_prov
    if _recovery_worker_finished(arbiter, zid, restored):
        snapshot['is_finished'] = True
        snapshot['stage'] = 'finished'
    if hasattr(arbiter, 'get_retext_seq'):
        snapshot['retext_seq'] = arbiter.get_retext_seq(zid)


def _optional_qs_client_id(qs: Mapping[str, Sequence[str]]) -> Optional[str]:
    vals = qs.get('client_id')
    if not vals:
        return None
    raw = str(vals[0] or '').strip()
    return raw or None


def _attach_client_save_ordering_snapshot(snapshot: Dict[str, Any], arbiter: Any, zid: str, client_id: Optional[str]) -> None:
    if not client_id or not hasattr(arbiter, 'get_client_save_ordering_status'):
        return
    last_seq, in_flight = arbiter.get_client_save_ordering_status(zid, client_id)
    snapshot['client_last_save_seq'] = last_seq
    snapshot['client_in_flight_save_seqs'] = in_flight


def committed_recovery_snapshot(arbiter, zid, client_id: Optional[str] = None):
    adapter = getattr(arbiter, 'storage_adapter', None) or get_storage_adapter(
        arbiter.config, arbiter.resolved_paths, read_only=True)
    with arbiter._lock:
        raw_session = arbiter.sessions.get(zid)
        memo = dict(raw_session) if raw_session is not None else {}
        pre_revision = _session_cache_revision(raw_session)
    restored, headers, rows = recovery_storage_rows(arbiter, adapter, zid, memo)
    mapping = _load_controller_mapping(arbiter.resolved_paths['anki_mapping_file'])
    roles = get_role_fields(mapping, headers)
    rows = recovery_row_order(rows, headers, roles, memo)
    if adapter.backend_name != 'sqlite':
        from kardenwort_unresolved_work import tsv_sentence_projection
        restored.update(tsv_sentence_projection(headers, rows, roles))
    snapshot = dict(session_zid=zid, rows=recovery_update_rows(restored, rows, headers, roles),
                fingerprint=_session_fingerprint(adapter, zid, rows, headers, roles, restored=restored),
                translatedText=restored.get('sentence_translation', memo.get('translatedText', '')),
                sentences=restored.get('sentences', []))
    _apply_committed_recovery_metadata(snapshot, arbiter, zid, restored, memo)
    with arbiter._lock:
        current = arbiter.sessions.get(zid)
        if pre_revision is not None and _session_cache_revision(current) == pre_revision:
            current.update(headers=headers, data_rows=rows,
                fingerprint=snapshot['fingerprint'], translatedText=snapshot['translatedText'])
            _bump_arbiter_revision_locked(arbiter, zid)
    _attach_work_evidence(snapshot, arbiter, zid, restored)
    _attach_client_save_ordering_snapshot(snapshot, arbiter, zid, client_id)
    return snapshot


def _is_not_found_fault(exc: Exception) -> bool:
    return isinstance(exc, FileNotFoundError) or (
        isinstance(exc, StructuredError) and exc.error_code == ErrorCode.NOT_FOUND
    )


def _translate_storage_fault(exc: Exception, label: str) -> StructuredError:
    if isinstance(exc, (sqlite3.Error, QueryExecutionError)):
        return StructuredError(ErrorCode.CONFIGURATION_ERROR, f"SQLite storage unavailable: {exc}")
    if isinstance(exc, (UnicodeDecodeError, OSError)):
        return StructuredError(
            ErrorCode.CONFIGURATION_ERROR, f"Storage I/O unavailable while reading {label}: {exc}"
        )
    if isinstance(exc, StructuredError):
        return exc
    return StructuredError(ErrorCode.SERVER_ERROR, f"Unexpected storage fault while reading {label}: {exc}")


def _restore_session_strict(adapter: Any, session_zid: str) -> Tuple[Optional[Dict[str, Any]], Optional[Exception]]:
    """Restore session, returning (None, exc) ONLY on genuine NOT_FOUND; propagate all other storage faults."""
    try:
        return adapter.restore_session(session_zid), None
    except Exception as exc:
        if _is_not_found_fault(exc):
            return None, exc
        raise _translate_storage_fault(exc, f"session '{session_zid}'") from exc


def _synthesize_project_strict(
    project_id: int,
    config: Any,
    resolved_paths: Any,
    language: Optional[str],
    req_zid: str,
) -> Dict[str, Any]:
    """Synthesize project materials, raising 404 ONLY on genuine NOT_FOUND while propagating storage faults."""
    try:
        return synthesize_project_materials(
            project_id=project_id,
            config=config,
            resolved_paths=resolved_paths,
            language=language,
            zid=req_zid,
            read_only=True,
            enrich_headings=False,
        )
    except Exception as exc:
        if _is_not_found_fault(exc):
            raise StructuredError(
                ErrorCode.NOT_FOUND, f"Project '{project_id}' materials not found: {exc}"
            ) from exc
        raise _translate_storage_fault(exc, f"project '{project_id}'") from exc


def _read_sqlite_bundle_strict(adapter: Any, zid: str, restored: Any) -> Any:
    if restored is not None:
        return restored
    try:
        return adapter.db.get_session_bundle(zid)
    except (sqlite3.Error, QueryExecutionError) as db_err:
        raise StructuredError(ErrorCode.CONFIGURATION_ERROR, f"SQLite storage unavailable: {db_err}") from db_err


def _load_controller_mapping(mapping_path):
    if mapping_path is None:
        return None
    p = Path(mapping_path)
    if not p.exists():
        return None
    try:
        return load_anki_mapping(p)
    except (configparser.Error, UnicodeDecodeError, ValueError, OSError) as exc:
        raise StructuredError(
            ErrorCode.CONFIGURATION_ERROR,
            f"Malformed configured anki_mapping_file '{p.name}' ({type(exc).__name__})",
        ) from None


def _read_work_source(arbiter, zid, restored=None):
    adapter = getattr(arbiter, "storage_adapter", None) or get_storage_adapter(
        arbiter.config, arbiter.resolved_paths, read_only=True
    )
    if adapter.backend_name == 'sqlite':
        return 'sqlite', _read_sqlite_bundle_strict(adapter, zid, restored), {}
    if restored is None:
        restored, _ = _restore_session_strict(adapter, zid)
    if not restored:
        return 'tsv', None, {}
    mapping = _load_controller_mapping(arbiter.resolved_paths['anki_mapping_file'])
    roles = get_role_fields(mapping, restored.get('headers') or [])
    return 'tsv', restored, roles


def _attach_work_evidence(target, arbiter, zid, restored=None):
    from kardenwort_unresolved_work import (
        project_sqlite_work,
        project_sqlite_work_coverage,
        project_work,
        project_work_coverage,
        unavailable_coverage,
        unavailable_work,
        validate_work_envelope,
    )
    backend, source, roles = _read_work_source(arbiter, zid, restored)
    if backend == 'sqlite':
        work = project_sqlite_work(source)
        coverage = project_sqlite_work_coverage(source)
    elif source is None:
        work = unavailable_work()
        coverage = unavailable_coverage()
    else:
        work = project_work(source, roles)
        coverage = project_work_coverage(source, roles)
    coverage = dict(coverage, session_zid=zid, revision=arbiter._current_session_revision(zid))
    try:
        validate_work_envelope(work, coverage, session_zid=zid)
    except ValueError as err:
        raise StructuredError(ErrorCode.INVALID_STATE, f"Invalid work evidence envelope: {err}") from err
    target['unresolved_work'] = work
    target['work_coverage'] = coverage


def read_unresolved_work(arbiter, zid, restored=None):
    from kardenwort_unresolved_work import project_work, project_sqlite_work, unavailable_work
    backend, source, roles = _read_work_source(arbiter, zid, restored)
    if backend == 'sqlite':
        return project_sqlite_work(source)
    if source is None:
        return unavailable_work()
    return project_work(source, roles)


def validated_retext_request_id(value):
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,96}', value):
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, 'Invalid Re-text request identity')
    return value


def _reword_secrets(config, base_dir=None):
    return _secrets_store.collect_redaction_secrets(config, base_dir=base_dir)


def _reword_sources(rows, source):
    return (source,) + tuple(value for row in rows for value in row
                            if isinstance(value, str) and len(value) >= 4)


def _reword_failure(exc, config, rows, source, trace_id, base_dir=None):
    envelope = getattr(exc, 'envelope', None)
    if envelope is None:
        envelope = {'message': str(exc)}
    kind = envelope.get('diagnostic_kind', 'provider_rejected')
    if isinstance(exc, reword.InvalidRewordTarget) and not isinstance(exc, _enrichment_core.EnrichmentFailure):
        kind = 'invalid_batch'
    if kind not in provider_diagnostics.CAUSES:
        kind = 'provider_rejected'
    safe = provider_diagnostics.failure(kind, envelope, trace_id,
        _reword_secrets(config, base_dir=base_dir), _reword_sources(rows, source))
    return StructuredError(safe['error_code'], 'Re-word failed: ' + safe['message'],
        {key: safe[key] for key in ('trace_id', 'diagnostic_kind', 'retryable')})


def _count_token_order_sentences(words: Sequence[Mapping[str, Any]]) -> Dict[str, Set[str]]:
    counts: Dict[str, Set[str]] = {}
    for w in words:
        t_ord = str(w.get("token_order", ""))
        if t_ord:
            counts.setdefault(t_ord, set()).add(str(w.get("sentence_index", 1)))
    return counts


def _record_fallback_word_provenance(
    provs: Dict[Any, str],
    word: Mapping[str, Any],
    token_sentences: Mapping[str, Set[str]],
) -> None:
    w_prov = word.get("word_provenance")
    t_ord = str(word.get("token_order", ""))
    if not w_prov or not t_ord:
        return
    provs[f"{word.get('sentence_index', 1)}:{t_ord}"] = w_prov
    if len(token_sentences.get(t_ord, ())) != 1:
        return
    provs[t_ord] = w_prov
    if t_ord.isdigit():
        provs[int(t_ord)] = w_prov


def _build_sqlite_fallback_row_provenances(restored: Optional[Dict[str, Any]]) -> Dict[Any, str]:
    words = restored.get("words") if isinstance(restored, dict) else None
    if not words:
        return {}
    token_sentences = _count_token_order_sentences(words)
    provs: Dict[Any, str] = {}
    for w in words:
        _record_fallback_word_provenance(provs, w, token_sentences)
    return provs


def _reword_skip(provider, selection, rows, lemma_column):
    if provider == 'none':
        return 'provider_disabled', 'Re-word is disabled by the selected provider setting.'
    if not selection.rows:
        return 'no_targets', 'No words were selected for Re-word.'
    if provider != 'intellifiller' and not _reword_has_lemmas(selection, rows, lemma_column):
        return 'no_lemmas', 'The selected words have no lemmas to translate.'
    return None


def _reword_has_lemmas(selection, rows, column):
    if column < 0:
        return False
    return any(len(rows[index]) > column and rows[index][column].strip() for index in selection.rows)


ERROR_STATUS_MATRIX = {
    # Core & process lifecycle errors
    "UNHANDLED_EXCEPTION": 500,
    "INTERRUPTED": 409,
    "TIMEOUT": 504,
    "DESK_FAILED": 500,
    "KARDENWORT_FAILED": 500,
    "UNRAISABLE_EXCEPTION": 500,
    "DEPENDENCY_MISSING": 500,
    "INVALID_STATE": 500,
    "CONFIGURATION_ERROR": 500,
    # HTTP Server & API diagnostic error codes
    "INVALID_PAYLOAD": 400,
    "MISSING_FIELD": 400,
    "UNAUTHORIZED": 403,
    "TOKEN_NOT_CONFIGURED": 403,
    "NOT_FOUND": 404,
    "METHOD_NOT_ALLOWED": 405,
    "ROW_STALE": 409,
    "ROW_BUSY": 409,
    "SERVER_ERROR": 500,
    "LANGUAGE_MISMATCH": 422,
    # Anki export & import pipeline error codes
    "ERR_ANKI_NOT_RUNNING": 503,
    "ERR_ANKICONNECT_DISABLED": 503,
    "ERR_DECK_NOT_FOUND": 404,
    "ERR_NOTE_TYPE_MISMATCH": 422,
    # Database diagnostics error codes
    "MUTATION_NOT_ALLOWED": 403,
    "QUERY_FAILED": 500,
    "MIGRATION_FAILED": 500,
    "AMBIGUOUS_OCCURRENCE": 409,
    # Translation provider, network, and rate-limit error codes
    "ERR_CONNECTION_FAILED": 502,
    "ERR_DEEPL_AUTH": 502,
    "ERR_DEEPL_QUOTA": 429,
    "ERR_DEPENDENCY_MISSING": 503,
    "ERR_DNS_FAILED": 502,
    "ERR_GOOGLE_RATE_LIMIT": 429,
    "ERR_HOST_UNREACHABLE": 502,
    "ERR_NETWORK_ERROR": 502,
    "ERR_NETWORK_UNREACHABLE": 503,
    "ERR_PROVIDER_COOLDOWN": 503,
    "ERR_QUOTA_EXCEEDED": 429,
    "ERR_RATE_LIMIT": 429,
    "ERR_TIMEOUT": 504,
    "ERR_TOO_MANY_REQUESTS": 429,
    "ERR_TRANSLATION_FAILED": 502,
    "ERR_UNSUPPORTED_PROVIDER": 400,
    # Enrichment & IntelliFiller pipeline error codes
    "ERR_ENRICHMENT_FAILED": 502,
    "ERR_INTELLIFILLER_CRASH": 502,
    "ERR_INTELLIFILLER_FAILED": 502,
    # Reprocess, retext, and source artifact error codes
    "ERR_REPROCESS_FAILED": 500,
    "ERR_RETEXT_FAILED": 500,
    "ERR_SOURCE_FILE_MISSING": 404,
    # Progressive completion and persistence error codes
    "ERR_PROGRESSIVE_FINALIZATION_FAILED": 500,
    "ERR_PROGRESSIVE_STARTUP_FAILED": 500,
    "ERR_PROGRESSIVE_TASK_FAILED": 500,
    "ERR_PROGRESSIVE_WORKER_FAILED": 500,
    "ERR_SENTENCE_PERSISTENCE_FAILED": 500,
    "ERR_SENTENCE_TRANSLATION_FAILED": 502,
    "ERR_SESSION_DELETED": 404,
    "ERR_TRANSLATION_PERSISTENCE_FAILED": 500,
}

_DRAFT_SESSIONS: Dict[str, dict] = {}
_DRAFT_SESSIONS_LOCK = threading.Lock()
_DRAFT_META: Dict[str, dict] = {}
_DRAFT_SEQ = 0
_DEFAULT_DRAFT_SESSION_MAX = 128
_DEFAULT_DRAFT_SESSION_TTL_SECONDS = 1800.0
_DEFAULT_SESSION_CACHE_MAX = 128
_DEFAULT_SESSION_CACHE_IDLE_TTL_SECONDS = 3600.0
_DEFAULT_ENRICHMENT_CACHE_MAX = 4096
_DEFAULT_ENRICHMENT_CACHE_TTL_SECONDS = 3600.0
_DEFAULT_TRANSLATION_CACHE_MAX = 10000
_DEFAULT_TRANSLATION_CACHE_TTL_SECONDS = 3600.0
_DEFAULT_GENERATION_FENCE_MAX = 1024
_RENDERED_SESSION_ALIASES: Dict[str, str] = {}
_RENDERED_SESSION_ALIASES_LOCK = threading.Lock()
_MAX_RENDERED_SESSION_ALIASES = 256


def _monotonic_now() -> float:
    fn = getattr(time, "monotonic", None)
    return float(fn() if callable(fn) else time.time())


def _positive_int_config(config: Any, section: str, option: str, default: int) -> int:
    if config is None or not hasattr(config, "getint"):
        return default
    try:
        value = config.getint(section, option, fallback=default)
    except (ValueError, TypeError):
        return default
    return value if value > 0 else default


def _positive_float_config(config: Any, section: str, option: str, default: float) -> float:
    if config is None or not hasattr(config, "getfloat"):
        return default
    try:
        value = config.getfloat(section, option, fallback=default)
    except (ValueError, TypeError):
        return default
    return value if value > 0 else default


def _next_draft_seq_locked() -> int:
    global _DRAFT_SEQ
    _DRAFT_SEQ += 1
    return _DRAFT_SEQ


def _ensure_draft_meta_locked(zid: str, draft: dict, now: float) -> dict:
    meta = _DRAFT_META.get(zid)
    if meta is not None and meta.get("draft_ref") is draft:
        return meta
    meta = {
        "draft_id": _next_draft_seq_locked(),
        "draft_ref": draft,
        "created_at": now,
        "claimed_by": None,
        "language_committed": None,
    }
    _DRAFT_META[zid] = meta
    return meta


def _prune_idle_drafts_locked(
    max_entries: int,
    ttl_seconds: float,
    now: float,
    protected_zid: Optional[str] = None,
) -> None:
    stale_meta = [z for z in list(_DRAFT_META) if z not in _DRAFT_SESSIONS]
    for z in stale_meta:
        _DRAFT_META.pop(z, None)
    unclaimed = []
    has_protected_unclaimed = False
    for z, draft in list(_DRAFT_SESSIONS.items()):
        meta = _ensure_draft_meta_locked(z, draft, now)
        if meta["claimed_by"] is not None:
            continue
        if protected_zid is not None and z == protected_zid:
            has_protected_unclaimed = True
            continue
        if (now - meta["created_at"]) > ttl_seconds:
            _DRAFT_SESSIONS.pop(z, None)
            _DRAFT_META.pop(z, None)
        else:
            unclaimed.append((meta["created_at"], meta["draft_id"], z))
    unclaimed.sort()
    keep_limit = max(1, max_entries) - (1 if has_protected_unclaimed else 0)
    excess = len(unclaimed) - max(0, keep_limit)
    for _, _, z in unclaimed[:max(0, excess)]:
        _DRAFT_SESSIONS.pop(z, None)
        _DRAFT_META.pop(z, None)


def _store_draft_session(
    zid: str,
    draft: dict,
    *,
    config: Any = None,
    max_entries: Optional[int] = None,
    ttl_seconds: Optional[float] = None,
    now: Optional[float] = None,
) -> None:
    stamp = _monotonic_now() if now is None else float(now)
    cap = max_entries if max_entries is not None else _positive_int_config(
        config, "server", "draft_session_max", _DEFAULT_DRAFT_SESSION_MAX
    )
    ttl = ttl_seconds if ttl_seconds is not None else _positive_float_config(
        config, "server", "draft_session_ttl_seconds", _DEFAULT_DRAFT_SESSION_TTL_SECONDS
    )
    with _DRAFT_SESSIONS_LOCK:
        _DRAFT_SESSIONS[zid] = draft
        _DRAFT_META[zid] = {
            "draft_id": _next_draft_seq_locked(),
            "draft_ref": draft,
            "created_at": stamp,
            "claimed_by": None,
            "language_committed": None,
        }
        _prune_idle_drafts_locked(cap, ttl, stamp, protected_zid=zid)


def _claim_draft_session(
    zid: str,
    *,
    config: Any = None,
    ttl_seconds: Optional[float] = None,
    now: Optional[float] = None,
) -> Tuple[Optional[dict], Optional[int], Optional[str], bool]:
    stamp = _monotonic_now() if now is None else float(now)
    ttl = ttl_seconds if ttl_seconds is not None else _positive_float_config(
        config, "server", "draft_session_ttl_seconds", _DEFAULT_DRAFT_SESSION_TTL_SECONDS
    )
    with _DRAFT_SESSIONS_LOCK:
        draft = _DRAFT_SESSIONS.get(zid)
        if draft is None:
            _DRAFT_META.pop(zid, None)
            return None, None, None, False
        meta = _ensure_draft_meta_locked(zid, draft, stamp)
        if meta["claimed_by"] is not None:
            return None, None, None, True
        if (stamp - meta["created_at"]) > ttl:
            _DRAFT_SESSIONS.pop(zid, None)
            _DRAFT_META.pop(zid, None)
            return None, None, None, False
        claim_token = _next_draft_seq_locked()
        meta["claimed_by"] = claim_token
        return draft, claim_token, meta.get("language_committed"), False


def _mark_draft_language_committed(zid: str, claim_token: int, language: str) -> None:
    with _DRAFT_SESSIONS_LOCK:
        meta = _DRAFT_META.get(zid)
        if meta is not None and meta.get("claimed_by") == claim_token:
            meta["language_committed"] = language


def _complete_draft_session(zid: str, claim_token: int, draft_ref: dict) -> None:
    with _DRAFT_SESSIONS_LOCK:
        meta = _DRAFT_META.get(zid)
        if (
            meta is not None
            and meta.get("claimed_by") == claim_token
            and _DRAFT_SESSIONS.get(zid) is draft_ref
        ):
            _DRAFT_SESSIONS.pop(zid, None)
            _DRAFT_META.pop(zid, None)


def _release_draft_claim(zid: str, claim_token: int, draft_ref: dict) -> None:
    with _DRAFT_SESSIONS_LOCK:
        if _DRAFT_SESSIONS.get(zid) is not draft_ref:
            return
        meta = _DRAFT_META.get(zid)
        if meta is not None and meta.get("claimed_by") == claim_token:
            meta["claimed_by"] = None


def _cancel_draft_session(zid: str) -> None:
    with _DRAFT_SESSIONS_LOCK:
        _DRAFT_SESSIONS.pop(zid, None)
        _DRAFT_META.pop(zid, None)


def _resolve_rendered_session_zid(html_result: Any, fallback_zid: str) -> str:
    if not isinstance(html_result, str) or not html_result:
        return fallback_zid
    for island_id in ("kardenwort-bootstrap", "session-data"):
        match = re.search(
            rf'<script[^>]*\bid="{island_id}"[^>]*>(.*?)</script>',
            html_result,
            re.S,
        )
        if not match:
            continue
        try:
            payload = json.loads(match.group(1))
        except (ValueError, TypeError) as parse_err:
            logger.debug("Skipping non-JSON rendered bootstrap script during ZID resolution: %s", parse_err)
            continue
        if isinstance(payload, dict):
            resolved = str(payload.get("session_zid") or payload.get("zid") or "").strip()
            if resolved:
                return resolved
    return fallback_zid


def _remember_session_alias(requested_zid: Optional[str], resolved_zid: Optional[str]) -> None:
    req = str(requested_zid or "").strip()
    res = str(resolved_zid or "").strip()
    if not req or not res or req == res:
        return
    with _RENDERED_SESSION_ALIASES_LOCK:
        _RENDERED_SESSION_ALIASES[req] = res
        while len(_RENDERED_SESSION_ALIASES) > _MAX_RENDERED_SESSION_ALIASES:
            oldest = next(iter(_RENDERED_SESSION_ALIASES))
            del _RENDERED_SESSION_ALIASES[oldest]


def _lookup_session_alias(requested_zid: Optional[str]) -> Optional[str]:
    req = str(requested_zid or "").strip()
    if not req:
        return None
    with _RENDERED_SESSION_ALIASES_LOCK:
        return _RENDERED_SESSION_ALIASES.get(req)


# ---------------------------------------------------------------------------
# Windows Job Object Helper for Process Supervision
# ---------------------------------------------------------------------------
def _configure_win32_job_api(kernel32):
    import ctypes
    import ctypes.wintypes as wt

    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wt.HANDLE
    kernel32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
    kernel32.SetInformationJobObject.restype = wt.BOOL
    kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel32.OpenProcess.restype = wt.HANDLE
    kernel32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wt.BOOL
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.CloseHandle.restype = wt.BOOL
    return kernel32


class WindowsJobObject:
    """
    Manages a Windows Job Object configured with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE.
    When the parent process terminates or closes the job handle, Windows kernel
    automatically and cleanly terminates all child processes in the job.
    """

    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    JobObjectExtendedLimitInformation = 9

    def __init__(self):
        self.job_handle = None
        self._init_job()

    def _init_job(self):
        if sys.platform != "win32":
            return
        import ctypes
        import ctypes.wintypes

        kernel32 = None
        created_handle = None
        try:
            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ('ReadOperationCount', ctypes.c_uint64),
                    ('WriteOperationCount', ctypes.c_uint64),
                    ('OtherOperationCount', ctypes.c_uint64),
                    ('ReadTransferCount', ctypes.c_uint64),
                    ('WriteTransferCount', ctypes.c_uint64),
                    ('OtherTransferCount', ctypes.c_uint64),
                ]

            class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ('PerProcessUserTimeLimit', ctypes.c_int64),
                    ('PerJobUserTimeLimit', ctypes.c_int64),
                    ('LimitFlags', ctypes.wintypes.DWORD),
                    ('MinimumWorkingSetSize', ctypes.c_size_t),
                    ('MaximumWorkingSetSize', ctypes.c_size_t),
                    ('ActiveProcessLimit', ctypes.wintypes.DWORD),
                    ('Affinity', ctypes.c_size_t),
                    ('PriorityClass', ctypes.wintypes.DWORD),
                    ('SchedulingClass', ctypes.wintypes.DWORD),
                ]

            class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ('BasicLimitInformation', JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ('IoInfo', IO_COUNTERS),
                    ('ProcessMemoryLimit', ctypes.c_size_t),
                    ('JobMemoryLimit', ctypes.c_size_t),
                    ('PeakProcessMemoryLimit', ctypes.c_size_t),
                    ('PeakJobMemoryLimit', ctypes.c_size_t),
                ]

            kernel32 = _configure_win32_job_api(ctypes.WinDLL('kernel32', use_last_error=True))
            created_handle = kernel32.CreateJobObjectW(None, None)
            if not created_handle:
                err = ctypes.get_last_error()
                logger.warning(f"Failed to create Windows Job Object: error {err}")
                return

            info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = self.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            success = kernel32.SetInformationJobObject(
                created_handle,
                self.JobObjectExtendedLimitInformation,
                ctypes.byref(info),
                ctypes.sizeof(info)
            )
            if not success:
                err = ctypes.get_last_error()
                logger.warning(f"Failed to set Job Object information: error {err}")
                kernel32.CloseHandle(created_handle)
                return
            self.job_handle = created_handle
            created_handle = None
            logger.info("Windows Job Object initialized with KILL_ON_JOB_CLOSE")
        except Exception as e:
            logger.warning(f"Error setting up Windows Job Object: {e}")
            if created_handle and kernel32 is not None:
                try:
                    kernel32.CloseHandle(created_handle)
                except OSError as close_err:
                    logger.debug("Failed closing Windows Job handle after init failure: %s", close_err)
            self.job_handle = None

    def assign_process(self, proc: subprocess.Popen) -> bool:
        if sys.platform != "win32" or not self.job_handle or not proc:
            return False
        import ctypes
        kernel32 = None
        owned_handle = None
        try:
            kernel32 = _configure_win32_job_api(ctypes.WinDLL('kernel32', use_last_error=True))
            handle = getattr(proc, '_handle', None)
            if not handle and hasattr(proc, 'pid'):
                PROCESS_SET_QUOTA = 0x0100
                PROCESS_TERMINATE = 0x0001
                owned_handle = kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, proc.pid)
                handle = owned_handle
            if handle:
                res = kernel32.AssignProcessToJobObject(self.job_handle, handle)
                if not res:
                    err = ctypes.get_last_error()
                    logger.warning(f"Failed to assign PID {proc.pid} to Job Object: error {err}")
                    return False
                return True
        except Exception as e:
            logger.warning(f"Exception assigning process to Job Object: {e}")
        finally:
            if owned_handle and kernel32 is not None:
                try:
                    kernel32.CloseHandle(owned_handle)
                except OSError as close_err:
                    logger.debug("Failed closing Windows process handle after Job assignment: %s", close_err)
        return False

    def close(self):
        if sys.platform != "win32" or not self.job_handle:
            return
        import ctypes
        kernel32 = _configure_win32_job_api(ctypes.WinDLL('kernel32', use_last_error=True))
        if not kernel32.CloseHandle(self.job_handle):
            raise ctypes.WinError(ctypes.get_last_error())
        self.job_handle = None


# ---------------------------------------------------------------------------
# Sidecar Process Supervisor
# ---------------------------------------------------------------------------
def _format_http_host(host: str) -> str:
    return format_http_host(host)


class SidecarService:
    def __init__(self, name: str, port: int, launch_cmd: List[str], cwd: Optional[Path] = None, health_path: str = "/health", host: str = "127.0.0.1"):
        self._lock = threading.RLock()
        self._spawn_lock = threading.Lock()
        self.name = name
        self.host = host
        self.port = port
        self.launch_cmd = launch_cmd
        self.cwd = cwd
        self.health_path = health_path
        self.process: Optional[subprocess.Popen] = None
        self.is_healthy: bool = False
        self.last_check: float = 0.0
        self.restart_count: int = 0
        self.managed_by_supervisor: bool = False
        self.consecutive_failures: int = 0
        self.spawn_time: float = 0.0
        self.health_data: Optional[Dict[str, Any]] = None

    def url(self) -> str:
        return f"http://{_format_http_host(self.host)}:{self.port}"

    def record_health(self, is_healthy: bool, health_data: Optional[Dict[str, Any]], checked_at: float) -> None:
        with self._lock:
            self.is_healthy = is_healthy
            self.health_data = copy.deepcopy(health_data) if isinstance(health_data, dict) else None
            self.last_check = checked_at

    def reset_failures(self) -> None:
        with self._lock:
            self.consecutive_failures = 0

    def mark_started(self, proc: subprocess.Popen, started_at: float) -> None:
        with self._lock:
            self.process = proc
            self.managed_by_supervisor = True
            self.spawn_time = started_at
            self.consecutive_failures = 0

    def managed_process(self) -> Optional[subprocess.Popen]:
        with self._lock:
            return self.process if self.managed_by_supervisor else None

    def reuse_if_healthy(self) -> bool:
        with self._lock:
            self.managed_by_supervisor = bool(
                self.managed_by_supervisor and self.process is not None and self.process.poll() is None
            )
            return self.managed_by_supervisor

    def increment_restart(self) -> None:
        with self._lock:
            self.restart_count += 1
            self.consecutive_failures = 0

    def record_failure_if_past_grace(self, now: float, grace_seconds: float = 20.0) -> int:
        with self._lock:
            if now - self.spawn_time < grace_seconds:
                return 0
            self.consecutive_failures += 1
            return self.consecutive_failures

    @staticmethod
    def _extract_argos_status(health_data: Optional[Dict[str, Any]], is_healthy: bool) -> Optional[str]:
        if isinstance(health_data, dict):
            providers = health_data.get("providers")
            if isinstance(providers, dict) and providers.get("argos"):
                return providers.get("argos")
        return "available" if is_healthy else None

    def snapshot_status(self, *, include_details: bool = False) -> Dict[str, Any]:
        with self._lock:
            entry: Dict[str, Any] = {
                "port": self.port,
                "healthy": self.is_healthy,
                "managed": self.managed_by_supervisor,
            }
            if include_details:
                pid = self.process.pid if self.process and self.process.poll() is None else None
                entry["pid"] = pid
                entry["restart_count"] = self.restart_count
                entry["last_check"] = self.last_check
            if self.name == "translation":
                argos_status = self._extract_argos_status(self.health_data, self.is_healthy)
                if argos_status:
                    entry["argos"] = argos_status
            return entry


_CONFIG_BOOL_STATES = {
    "1": True,
    "yes": True,
    "true": True,
    "on": True,
    "0": False,
    "no": False,
    "false": False,
    "off": False,
}


def _parse_positive_int_option(
    config: Any,
    section: str,
    option: str,
    default: Optional[str] = None,
) -> Optional[str]:
    raw = config.get(section, option, fallback=default)
    if raw is None or not str(raw).strip():
        return None
    text = str(raw).strip()
    try:
        value = int(text)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"Invalid [{section}].{option}: {raw!r} (expected positive integer)") from exc
    if value <= 0:
        raise ValueError(f"Invalid [{section}].{option}: {raw!r} (expected positive integer)")
    return str(value)


def _parse_non_negative_float_option(config: Any, section: str, option: str) -> Optional[str]:
    raw = config.get(section, option, fallback=None)
    if raw is None or not str(raw).strip():
        return None
    text = str(raw).strip()
    try:
        value = float(text)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"Invalid [{section}].{option}: {raw!r} (expected non-negative float)") from exc
    if not math.isfinite(value) or math.copysign(1.0, value) < 0:
        raise ValueError(f"Invalid [{section}].{option}: {raw!r} (expected non-negative float)")
    return text


def _read_service_option(config: Any, option: str) -> str:
    if not config:
        return ""
    value = config.get(SEC_SERVICES, option, fallback="")
    return str(value).strip() if value is not None else ""


def _parse_non_negative_int_option(config: Any, section: str, option: str) -> Optional[str]:
    if not config:
        return None
    raw = config.get(section, option, fallback=None)
    if raw is None or not str(raw).strip():
        return None
    text = str(raw).strip()
    try:
        value = int(text)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"Invalid [{section}].{option}: {raw!r} (expected non-negative integer)") from exc
    if value < 0 or text.startswith("-"):
        raise ValueError(f"Invalid [{section}].{option}: {raw!r} (expected non-negative integer)")
    return str(value)


def _parse_bool_option(config: Any, section: str, option: str, default: bool) -> bool:
    raw = config.get(section, option, fallback=None)
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    normalized = str(raw).strip().lower()
    if normalized not in _CONFIG_BOOL_STATES:
        raise ValueError(f"Invalid [{section}].{option}: {raw!r} (expected boolean)")
    return _CONFIG_BOOL_STATES[normalized]


_TRANSLATION_SIDECAR_VALUE_SPECS = (
    ("google_max_concurrency", "--google-concurrency", _parse_positive_int_option, (None,)),
    ("google_request_delay", "--google-delay", _parse_non_negative_float_option, ()),
    ("cache_size", "--cache-size", _parse_positive_int_option, (None,)),
    ("argos_concurrency", "--argos-concurrency", _parse_positive_int_option, ("2",)),
)
_TRANSLATION_SIDECAR_BOOL_SPECS = (
    ("enable_translation_cache", True, ("--no-cache", None)),
    ("auto_provider_failover", True, (None, "--auto-failover")),
    ("warmup_argos", True, ("--no-warmup-argos", "--warmup-argos")),
)


def _build_translation_sidecar_args(config: Any) -> List[str]:
    if not config:
        return []
    args: List[str] = []
    for option, flag, parser, extra in _TRANSLATION_SIDECAR_VALUE_SPECS:
        value = parser(config, SEC_TRANSLATION, option, *extra)
        if value is not None:
            args.extend((flag, value))
    for option, default, flag_pair in _TRANSLATION_SIDECAR_BOOL_SPECS:
        flag = flag_pair[_parse_bool_option(config, SEC_TRANSLATION, option, default)]
        if flag:
            args.append(flag)
    return args


class _SupervisorState(Enum):
    IDLE = "idle"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    STOP_FAILED = "stop_failed"


class ProcessSupervisor:
    """
    Supervises background HTTP microservices (SpaCy 8081, Translation 8082, IntelliFiller 8083).
    Performs periodic health probes, handles restarts, and attaches child processes to Windows Job Object.
    """

    def __init__(self, config: Any, resolved_paths: Dict[str, Any], enabled: bool = True):
        self.config = config
        self.resolved_paths = resolved_paths
        self.enabled = enabled
        self.job = WindowsJobObject()
        self.services: Dict[str, SidecarService] = {}
        self._monitor_stop = threading.Event()
        self._monitor_error = None
        self._monitor_thread: Optional[threading.Thread] = None
        self._startup_error: Optional[BaseException] = None
        self._startup_thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._state_cond = threading.Condition(self._state_lock)
        self._state = _SupervisorState.IDLE
        self._generation = 0
        try:
            self._setup_service_definitions()
        except BaseException as error:
            errors = run_cleanup([self.job.close])
            if errors:
                raise BaseExceptionGroup('Supervisor initialization failed', [error, *errors])
            raise

    def _setup_service_definitions(self):
        desk_dir = Path(__file__).resolve().parent
        workspace_parent = desk_dir.parent

        # 1. SpaCy Linguistic Server (Port 8081)
        spacy_url_str = _read_service_option(self.config, 'spacy_server_url')
        parsed_spacy = urllib.parse.urlparse(spacy_url_str) if spacy_url_str else None
        spacy_host = (parsed_spacy.hostname if parsed_spacy and parsed_spacy.hostname else "127.0.0.1")
        spacy_port = (parsed_spacy.port if parsed_spacy and parsed_spacy.port else 8081)

        spacy_python = self.resolved_paths.get('kardenwort_python', sys.executable)
        kardenwort_ws = self.resolved_paths.get('kardenwort_workspace', workspace_parent / "20241223170748-kardenwort")
        spacy_script = Path(kardenwort_ws) / "src" / "kardenwort" / "server" / "spacy_server.py"
        if not spacy_script.exists():
            spacy_cmd = [str(spacy_python), "-m", "kardenwort.server.spacy_server", "--port", str(spacy_port)]
        else:
            spacy_cmd = [str(spacy_python), str(spacy_script), "--port", str(spacy_port)]

        spacy_ttl = _parse_non_negative_int_option(self.config, SEC_SERVICES, 'spacy_model_idle_ttl')
        if spacy_ttl is not None and spacy_ttl != '0':
            spacy_cmd.extend(["--model-ttl", spacy_ttl])

        self.services["spacy"] = SidecarService(
            name="spacy",
            port=spacy_port,
            launch_cmd=spacy_cmd,
            cwd=Path(kardenwort_ws) if Path(kardenwort_ws).exists() else desk_dir,
            health_path="/health",
            host=spacy_host
        )

        # 2. Translation Server (Port 8082)
        trans_url_str = _read_service_option(self.config, 'translation_server_url')
        parsed_trans = urllib.parse.urlparse(trans_url_str) if trans_url_str else None
        trans_host = (parsed_trans.hostname if parsed_trans and parsed_trans.hostname else "127.0.0.1")
        trans_port = (parsed_trans.port if parsed_trans and parsed_trans.port else 8082)

        trans_python = self.resolved_paths.get('deep_translator_python', sys.executable)
        trans_ws = workspace_parent / "20241122093311-deep-translator"
        trans_script = trans_ws / "translate_server.py"
        if not trans_script.exists():
            trans_fork = workspace_parent / "20260209094544-deep-translator" / "translate_server.py"
            if trans_fork.exists():
                trans_script = trans_fork

        trans_cmd = [str(trans_python), str(trans_script), "--port", str(trans_port)]
        trans_cmd.extend(_build_translation_sidecar_args(self.config))

        self.services["translation"] = SidecarService(
            name="translation",
            port=trans_port,
            launch_cmd=trans_cmd,
            cwd=trans_script.parent if trans_script.exists() else desk_dir,
            health_path="/health",
            host=trans_host
        )

        # 3. IntelliFiller Server (Port 8083)
        intelli_url_str = _read_service_option(self.config, 'intellifiller_server_url')
        parsed_intelli = urllib.parse.urlparse(intelli_url_str) if intelli_url_str else None
        intelli_host = (parsed_intelli.hostname if parsed_intelli and parsed_intelli.hostname else "127.0.0.1")
        intelli_port = (parsed_intelli.port if parsed_intelli and parsed_intelli.port else 8083)
        intelli_python = (
            self.resolved_paths.get('intellifiller_python')
            or self.resolved_paths.get('kardenwort_python')
            or sys.executable
        )
        intelli_script = self.resolved_paths.get('intellifiller_headless')
        if not intelli_script or not Path(intelli_script).exists():
            intelli_ws = workspace_parent / "20251206123938-intellifiller-ai-addon-for-anki"
            intelli_script = intelli_ws / "IntelliFiller" / "headless_entrypoint.py"
            if not intelli_script.exists():
                intelli_script = intelli_ws / "headless_entrypoint.py"
        else:
            intelli_script = Path(intelli_script)

        intelli_cmd = [str(intelli_python), str(intelli_script), "--serve", "--port", str(intelli_port)]
        self.services["intellifiller"] = SidecarService(
            name="intellifiller",
            port=intelli_port,
            launch_cmd=intelli_cmd,
            cwd=intelli_script.parent.parent if intelli_script.exists() else desk_dir,
            health_path="/health",
            host=intelli_host
        )

    def probe_health(self, service: SidecarService, timeout: float = 1.0) -> bool:
        url = f"{service.url()}{service.health_path}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Kardenwort-Supervisor/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status == 200:
                    try:
                        parsed = json.loads(resp.read().decode('utf-8'))
                    except (ValueError, UnicodeDecodeError):
                        parsed = {}
                    service.record_health(True, parsed if isinstance(parsed, dict) else {}, time.time())
                    return True
        except PermissionError:
            raise
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as probe_err:
            logger.debug("Sidecar health probe failed for %s: %s", service.name, probe_err)
        service.record_health(False, None, time.time())
        return False

    def _active_stop_event(self, stop_event: Optional[threading.Event]) -> threading.Event:
        return self._monitor_stop if stop_event is None else stop_event

    def _is_generation_cancelled(
        self,
        generation: Optional[int] = None,
        stop_event: Optional[threading.Event] = None,
    ) -> bool:
        if stop_event is not None and stop_event.is_set():
            return True
        with self._state_lock:
            if self._monitor_stop.is_set():
                return True
            if self._state in (_SupervisorState.STOPPING, _SupervisorState.STOPPED, _SupervisorState.STOP_FAILED):
                return True
            return generation is not None and self._generation != generation

    def _begin_start_generation(self) -> Tuple[int, threading.Event]:
        with self._state_cond:
            while self._state == _SupervisorState.STOPPING:
                self._state_cond.wait()
            if self._state in (_SupervisorState.STARTING, _SupervisorState.RUNNING):
                raise RuntimeError('Supervisor is already running')
            if self._state == _SupervisorState.STOP_FAILED:
                raise RuntimeError('Supervisor cannot restart after failed shutdown')
            if self._state == _SupervisorState.STOPPED and self.job.job_handle is None:
                self.job = WindowsJobObject()
            self._generation += 1
            stop_event = threading.Event()
            self._monitor_stop = stop_event
            self._state = _SupervisorState.STARTING
            return self._generation, stop_event

    def _abort_failed_start(self, generation: int) -> None:
        with self._state_cond:
            if self._generation == generation and self._state == _SupervisorState.STARTING:
                self._state = _SupervisorState.IDLE
                self._state_cond.notify_all()

    def spawn_service(
        self,
        service: SidecarService,
        generation: Optional[int] = None,
        stop_event: Optional[threading.Event] = None,
    ) -> bool:
        with service._spawn_lock:
            active_event = self._active_stop_event(stop_event)
            if self._is_generation_cancelled(generation, active_event):
                return False
            if self.probe_health(service, timeout=0.5):
                if self._is_generation_cancelled(generation, active_event):
                    return False
                return self._reuse_healthy_service(service)
            if self._is_generation_cancelled(generation, active_event):
                return False
            return self._replace_and_launch_service(service, generation, active_event)

    def _replace_and_launch_service(
        self,
        service: SidecarService,
        generation: Optional[int],
        stop_event: threading.Event,
    ) -> bool:
        proc = service.managed_process()
        if proc is not None:
            stop_owned_process(proc)
        if self._is_generation_cancelled(generation, stop_event):
            return False
        return self._launch_service(service, generation=generation, stop_event=stop_event)

    def _reuse_healthy_service(self, service):
        owner = 'managed' if service.reuse_if_healthy() else 'external'
        logger.info(f"Sidecar '{service.name}' on port {service.port} is already running ({owner}).")
        return True

    @staticmethod
    def _service_script_available(cmd):
        script = Path(cmd[1]) if len(cmd) > 1 else None
        return not script or script.exists() or (len(cmd) > 2 and cmd[1] == '-m')

    def _launch_service(
        self,
        service,
        generation: Optional[int] = None,
        stop_event: Optional[threading.Event] = None,
    ):
        if not self._service_script_available(service.launch_cmd):
            logger.warning(f"Cannot launch sidecar '{service.name}': script does not exist.")
            return False
        active_event = self._active_stop_event(stop_event)
        if self._is_generation_cancelled(generation, active_event):
            return False
        try:
            self._create_service_process(service)
            return self._await_service_health(service, generation=generation, stop_event=active_event)
        except Exception as error:
            logger.error(f"Failed to spawn sidecar '{service.name}': {error}")
            return False

    def _create_service_process(self, service):
        creationflags = 0x08000000 | 0x00000200 if sys.platform == 'win32' else 0
        env = os.environ.copy()
        env['PYTHONIOENCODING'] = 'utf-8'
        proc = subprocess.Popen(service.launch_cmd,
            cwd=str(service.cwd) if service.cwd else None,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=creationflags, close_fds=True, env=env)
        service.mark_started(proc, time.time())
        self.job.assign_process(proc)
        logger.info(f"Spawned sidecar '{service.name}' (PID: {proc.pid}) on port {service.port}")

    def _confirm_healthy_service(
        self,
        service: SidecarService,
        generation: Optional[int],
        active_event: threading.Event,
    ) -> bool:
        if self._is_generation_cancelled(generation, active_event):
            return False
        logger.info(f"Sidecar '{service.name}' is healthy on port {service.port}")
        return True

    def _await_service_health(
        self,
        service,
        generation: Optional[int] = None,
        stop_event: Optional[threading.Event] = None,
    ):
        active_event = self._active_stop_event(stop_event)
        deadline = time.monotonic() + 15.0
        while not self._is_generation_cancelled(generation, active_event) and time.monotonic() < deadline:
            proc = service.managed_process()
            if proc is not None and proc.poll() is not None:
                logger.warning(f"Sidecar '{service.name}' exited with code {proc.returncode}.")
                return False
            if self.probe_health(service, timeout=0.5):
                return self._confirm_healthy_service(service, generation, active_event)
            active_event.wait(0.3)
        if not self._is_generation_cancelled(generation, active_event):
            logger.warning(f"Sidecar '{service.name}' health probe did not respond within 15s.")
        return False

    def start(self):
        if not self.enabled:
            logger.info("Process supervisor is disabled.")
            return

        generation, stop_event = self._begin_start_generation()
        logger.info("Starting ProcessSupervisor sidecar services...")
        try:
            for svc in list(self.services.values()):
                if self._is_generation_cancelled(generation, stop_event):
                    return
                self.spawn_service(svc, generation=generation, stop_event=stop_event)
            self._start_monitor(generation=generation, stop_event=stop_event)
        except BaseException:
            self._abort_failed_start(generation)
            raise

    def start_background(self) -> Optional[threading.Thread]:
        if not self.enabled:
            logger.info("Process supervisor is disabled.")
            return None
        generation, stop_event = self._begin_start_generation()
        logger.info("Starting ProcessSupervisor sidecar services in background...")
        try:
            with self._state_lock:
                if self._generation != generation or stop_event.is_set():
                    return None
                self._startup_error = None
                thread = threading.Thread(
                    target=self._background_startup_loop,
                    args=(generation, stop_event),
                    name="SupervisorStartup",
                    daemon=False,
                )
                thread.start()
                self._startup_thread = thread
                return thread
        except BaseException:
            self._abort_failed_start(generation)
            raise

    def _background_startup_loop(self, generation: int, stop_event: threading.Event) -> None:
        try:
            self._spawn_services_parallel(generation, stop_event)
            if not self._is_generation_cancelled(generation, stop_event):
                self._start_monitor(generation=generation, stop_event=stop_event)
        except BaseException as error:
            self._startup_error = error
            self._abort_failed_start(generation)

    def _spawn_services_parallel(self, generation: int, stop_event: threading.Event) -> None:
        services = list(self.services.values())
        if not services:
            return
        errors: List[BaseException] = []
        errors_lock = threading.Lock()
        workers: List[threading.Thread] = []
        try:
            for svc in services:
                if self._is_generation_cancelled(generation, stop_event):
                    break
                worker = threading.Thread(
                    target=self._spawn_service_worker,
                    args=(svc, generation, stop_event, errors, errors_lock),
                    name=f"SidecarSpawn-{svc.name}",
                    daemon=False,
                )
                worker.start()
                workers.append(worker)
        finally:
            for worker in workers:
                worker.join()
        if errors:
            raise BaseExceptionGroup('Parallel sidecar startup failed', errors)

    def _spawn_service_worker(
        self,
        service: SidecarService,
        generation: int,
        stop_event: threading.Event,
        errors: List[BaseException],
        errors_lock: threading.Lock,
    ) -> None:
        try:
            if self._is_generation_cancelled(generation, stop_event):
                return
            self.spawn_service(service, generation=generation, stop_event=stop_event)
        except BaseException as error:
            with errors_lock:
                errors.append(error)

    def _claim_started_monitor(
        self,
        generation: int,
        stop_event: Optional[threading.Event],
    ) -> Optional[Tuple[int, threading.Event]]:
        active_event = self._active_stop_event(stop_event)
        if self._generation != generation or self._state != _SupervisorState.STARTING:
            return None
        if active_event.is_set():
            return None
        if self._monitor_thread is not None and self._monitor_thread.is_alive():
            raise RuntimeError('Supervisor watchdog is already running')
        return generation, active_event

    def _claim_monitor_generation(
        self,
        generation: Optional[int],
        stop_event: Optional[threading.Event],
    ) -> Optional[Tuple[int, threading.Event]]:
        if generation is not None:
            return self._claim_started_monitor(generation, stop_event)
        if self._monitor_thread is not None and self._monitor_thread.is_alive():
            raise RuntimeError('Supervisor watchdog is already running')
        if self._state != _SupervisorState.IDLE or self._monitor_stop.is_set():
            return None
        self._generation += 1
        fresh_event = threading.Event()
        self._monitor_stop = fresh_event
        return self._generation, fresh_event

    def _start_monitor(
        self,
        generation: Optional[int] = None,
        stop_event: Optional[threading.Event] = None,
    ) -> bool:
        with self._state_lock:
            claimed = self._claim_monitor_generation(generation, stop_event)
            if claimed is None:
                return False
            active_generation, active_event = claimed
            self._monitor_error = None
            thread = threading.Thread(
                target=self._supervision_loop,
                args=(active_generation, active_event),
                name="SupervisorWatchdog",
                daemon=False,
            )
            thread.start()
            self._monitor_thread = thread
            self._state = _SupervisorState.RUNNING
            return True

    def _supervision_loop(
        self,
        generation: Optional[int] = None,
        stop_event: Optional[threading.Event] = None,
    ):
        active_event = self._active_stop_event(stop_event)
        try:
            while not active_event.wait(5.0):
                for svc in list(self.services.values()):
                    if self._is_generation_cancelled(generation, active_event):
                        return
                    self._supervise_service(svc, generation=generation, stop_event=active_event)
        except BaseException as error:
            self._monitor_error = error

    def _supervise_service(
        self,
        svc,
        generation: Optional[int] = None,
        stop_event: Optional[threading.Event] = None,
    ):
        if self.probe_health(svc, timeout=1.5):
            svc.reset_failures()
            return
        with svc._lock:
            managed = svc.managed_by_supervisor
            proc = svc.process
        if not managed:
            return
        if proc is None or proc.poll() is not None:
            exit_code = getattr(proc, 'returncode', None)
            logger.warning(f"Managed sidecar '{svc.name}' process exited (exit code: {exit_code}). Restarting...")
            svc.increment_restart()
            self.spawn_service(svc, generation=generation, stop_event=stop_event)
            return
        failures = svc.record_failure_if_past_grace(time.time(), 20.0)
        if failures >= 3:
            logger.warning(f"Health probe failed {failures} consecutive times for managed sidecar '{svc.name}' on port {svc.port}. Restarting...")
            svc.increment_restart()
            self.spawn_service(svc, generation=generation, stop_event=stop_event)

    def _take_stop_threads(self) -> Tuple[Optional[threading.Thread], Optional[threading.Thread]]:
        return self._startup_thread, self._monitor_thread

    def _begin_stop(self) -> Tuple[bool, Optional[threading.Thread], Optional[threading.Thread]]:
        with self._state_cond:
            while self._state == _SupervisorState.STOPPING:
                self._state_cond.wait()
            if self._state == _SupervisorState.STOPPED:
                return False, None, None
            self._generation += 1
            self._monitor_stop.set()
            self._state = _SupervisorState.STOPPING
            startup_thread, monitor_thread = self._take_stop_threads()
            return True, startup_thread, monitor_thread

    def _finish_stop(self, errors: List[BaseException]) -> None:
        with self._state_cond:
            self._state = _SupervisorState.STOP_FAILED if errors else _SupervisorState.STOPPED
            self._state_cond.notify_all()

    def _join_startup(self, startup_thread: Optional[threading.Thread] = None) -> None:
        thread = self._startup_thread if startup_thread is None else startup_thread
        if thread is not None:
            thread.join(5)
            if thread.is_alive():
                raise TimeoutError('Supervisor startup worker did not terminate')
        if self._startup_error is not None:
            error = self._startup_error
            self._startup_error = None
            raise error

    def _join_monitor(self, monitor_thread: Optional[threading.Thread] = None):
        thread = self._monitor_thread if monitor_thread is None else monitor_thread
        if thread is not None:
            thread.join(5)
            if thread.is_alive():
                raise TimeoutError('Supervisor watchdog did not terminate')
        if self._monitor_error is not None:
            raise self._monitor_error

    def _stop_services(self):
        processes = []
        for svc in list(self.services.values()):
            with svc._spawn_lock:
                proc = svc.managed_process()
            if proc is not None:
                processes.append(proc)
        errors = run_cleanup([lambda process=process: stop_owned_process(process) for process in processes])
        if errors:
            raise BaseExceptionGroup('Managed sidecar disposal failed', errors)

    def stop(self):
        should_stop, startup_thread, monitor_thread = self._begin_stop()
        if not should_stop:
            return
        logger.info("Stopping ProcessSupervisor and terminating managed sidecars...")
        errors: List[BaseException] = []
        try:
            errors = run_cleanup([
                lambda: self._join_startup(startup_thread),
                lambda: self._join_monitor(monitor_thread),
                self._stop_services,
                self.job.close,
            ])
        finally:
            self._finish_stop(errors)
        if errors:
            raise BaseExceptionGroup('Supervisor disposal failed', errors)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop()

    def get_status_report(self) -> Dict[str, Any]:
        return {name: svc.snapshot_status(include_details=True) for name, svc in self.services.items()}

    def get_service_status(self) -> Dict[str, Any]:
        """
        Returns a structured dictionary of sidecar health and ports.
        """
        return {name: svc.snapshot_status(include_details=False) for name, svc in self.services.items()}


@dataclass
class _InFlightProgressiveBatch:
    future: concurrent.futures.Future
    subscribers: List[Tuple[str, Optional[int]]]


# ---------------------------------------------------------------------------
# Centralized Controller Enrichment Task Queue
# ---------------------------------------------------------------------------
class EnrichmentQueue:
    """
    Centralized controller task queue with bounded worker concurrency,
    in-memory lemma deduplication cache, rate-limiting pacing, and in-flight request coalescing.
    """

    config = OperationConfiguration()

    def __init__(
        self,
        config: Any,
        resolved_paths: Dict[str, Any],
        max_workers: Optional[int] = None,
        translation_max_workers: Optional[int] = None,
    ):
        self.config = config
        self.resolved_paths = resolved_paths
        if max_workers is not None:
            self.max_workers = max(1, int(max_workers))
        elif config and hasattr(config, "getint"):
            self.max_workers = config.getint("intellifiller", "max_workers", fallback=1)
        else:
            self.max_workers = 1

        if translation_max_workers is not None:
            self.translation_max_workers = max(1, int(translation_max_workers))
        elif config and hasattr(config, "getint"):
            self.translation_max_workers = config.getint("translation", "google_max_concurrency", fallback=2)
        else:
            self.translation_max_workers = 2

        # Rate limiting pacing delay (seconds)
        if config and hasattr(config, "getfloat"):
            self.translation_delay = config.getfloat("translation", "google_request_delay", fallback=0.0)
        else:
            self.translation_delay = 0.0

        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self.max_workers,
            thread_name_prefix="EnrichmentWorker",
        )
        self._translation_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self.translation_max_workers,
            thread_name_prefix="TranslationWorker",
        )
        self._progressive_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=4,
            thread_name_prefix="ProgressiveWorker",
        )
        self._cache: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._cache_times: Dict[Tuple[str, str], float] = {}
        self._inflight_lemmas: Dict[Tuple[str, str], concurrent.futures.Future] = {}
        self._inflight_progressive_batches: Dict[Any, _InFlightProgressiveBatch] = {}
        self._lemma_trans_cache: Dict[Tuple[str, str, str], str] = {}
        self._lemma_trans_times: Dict[Tuple[str, str, str], float] = {}
        self._inflight_trans: Dict[Tuple[str, str, str], concurrent.futures.Future] = {}
        self._active_progressive_sessions: Dict[str, concurrent.futures.Future] = {}
        self._progressive_generations: Dict[str, int] = {}
        self._enrichment_cache_max = _positive_int_config(
            config, "intellifiller", "enrichment_cache_max", _DEFAULT_ENRICHMENT_CACHE_MAX
        )
        self._enrichment_cache_ttl = _positive_float_config(
            config, "intellifiller", "enrichment_cache_ttl_seconds", _DEFAULT_ENRICHMENT_CACHE_TTL_SECONDS
        )
        self._translation_cache_max = _positive_int_config(
            config, SEC_TRANSLATION, "cache_size", _DEFAULT_TRANSLATION_CACHE_MAX
        )
        self._translation_cache_ttl = _positive_float_config(
            config, SEC_TRANSLATION, "cache_ttl_seconds", _DEFAULT_TRANSLATION_CACHE_TTL_SECONDS
        )
        self._generation_fence_max = _positive_int_config(
            config, "server", "generation_fence_max", _DEFAULT_GENERATION_FENCE_MAX
        )
        self._unobserved_progressive_failures: List[BaseException] = []
        self._progressive_failures = self._unobserved_progressive_failures
        self._acknowledged_failures = deque(maxlen=64)
        self._shutting_down = False
        self._lock = threading.Lock()
        self._pacing_lock = threading.Lock()
        self._last_request_time = 0.0

    @staticmethod
    def _prune_memo_locked(cache: dict, times: dict, max_entries: int, ttl_seconds: float, now: float) -> None:
        expired = [k for k, ts in list(times.items()) if (now - ts) > ttl_seconds]
        for k in expired:
            cache.pop(k, None)
            times.pop(k, None)
        while len(cache) > max_entries:
            oldest = next(iter(cache))
            cache.pop(oldest, None)
            times.pop(oldest, None)

    def _put_memo_locked(self, cache: dict, times: dict, key: Any, value: Any, max_entries: int, ttl_seconds: float, now: Optional[float] = None) -> None:
        stamp = _monotonic_now() if now is None else float(now)
        cache.pop(key, None)
        cache[key] = value
        times[key] = stamp
        self._prune_memo_locked(cache, times, max_entries, ttl_seconds, stamp)

    def _get_memo_locked(self, cache: dict, times: dict, key: Any, ttl_seconds: float, now: Optional[float] = None):
        if key not in cache:
            return None
        stamp = _monotonic_now() if now is None else float(now)
        ts = times.get(key)
        if ts is not None and (stamp - ts) > ttl_seconds:
            cache.pop(key, None)
            times.pop(key, None)
            return None
        val = cache.pop(key)
        cache[key] = val
        times[key] = stamp
        return val

    def _prune_generations_locked(self) -> None:
        if len(self._progressive_generations) <= self._generation_fence_max:
            return
        pinned = set(self._active_progressive_sessions.keys())
        for batch in self._inflight_progressive_batches.values():
            pinned.update(s_zid for s_zid, _ in batch.subscribers)
        candidates = [z for z in list(self._progressive_generations) if z not in pinned]
        excess = len(self._progressive_generations) - self._generation_fence_max
        for z in candidates[:max(0, excess)]:
            self._progressive_generations.pop(z, None)

    def get_cached(self, lemma: str, language: str = "en") -> Optional[Dict[str, Any]]:
        norm_lemma = lemma.strip()
        norm_lang = (language or "en").strip()
        with self._lock:
            cached = self._get_memo_locked(self._cache, self._cache_times, (norm_lemma, norm_lang), self._enrichment_cache_ttl)
            return dict(cached) if cached is not None else None

    def set_cached(self, lemma: str, language: str, result: Dict[str, Any]):
        norm_lemma = lemma.strip()
        norm_lang = (language or "en").strip()
        with self._lock:
            self._put_memo_locked(
                self._cache, self._cache_times, (norm_lemma, norm_lang), dict(result),
                self._enrichment_cache_max, self._enrichment_cache_ttl,
            )

    def clear_cache(self):
        with self._lock:
            self._cache.clear()
            self._cache_times.clear()
            self._lemma_trans_cache.clear()
            self._lemma_trans_times.clear()

    def get_cached_translation(self, lemma: str, source_lang: str = "en", target_lang: str = "ru") -> Optional[str]:
        norm_lemma = (lemma or "").strip()
        norm_src = (source_lang or "en").strip()
        norm_tgt = (target_lang or "ru").strip()
        with self._lock:
            return self._get_memo_locked(
                self._lemma_trans_cache, self._lemma_trans_times,
                (norm_lemma, norm_src, norm_tgt), self._translation_cache_ttl,
            )

    def set_cached_translation(self, lemma: str, source_lang: str, target_lang: str, translation: str):
        norm_lemma = (lemma or "").strip()
        norm_src = (source_lang or "en").strip()
        norm_tgt = (target_lang or "ru").strip()
        with self._lock:
            self._put_memo_locked(
                self._lemma_trans_cache, self._lemma_trans_times,
                (norm_lemma, norm_src, norm_tgt), translation,
                self._translation_cache_max, self._translation_cache_ttl,
            )

    def prune_idle_caches(self, now: Optional[float] = None) -> None:
        stamp = _monotonic_now() if now is None else float(now)
        with self._lock:
            self._prune_memo_locked(self._cache, self._cache_times, self._enrichment_cache_max, self._enrichment_cache_ttl, stamp)
            self._prune_memo_locked(self._lemma_trans_cache, self._lemma_trans_times, self._translation_cache_max, self._translation_cache_ttl, stamp)
            self._prune_generations_locked()

    def translate_lemma(
        self,
        lemma: str,
        source_lang: str = "en",
        target_lang: str = "ru",
        provider: Optional[str] = None,
        zid: Optional[str] = None,
        trace_id: Optional[str] = None,
    ) -> str:
        norm_lemma = (lemma or "").strip()
        norm_src = (source_lang or "en").strip()
        norm_tgt = (target_lang or "ru").strip()
        if not norm_lemma:
            return ""

        key = (norm_lemma, norm_src, norm_tgt)
        fut = None
        with self._lock:
            cached = self._get_memo_locked(
                self._lemma_trans_cache, self._lemma_trans_times, key, self._translation_cache_ttl
            )
            if cached is not None:
                return cached
            if key in self._inflight_trans:
                fut = self._inflight_trans[key]
            else:
                fut = self._translation_executor.submit(
                    self._execute_translate_lemma,
                    norm_lemma,
                    norm_src,
                    norm_tgt,
                    provider,
                    zid,
                    trace_id,
                )
                self._inflight_trans[key] = fut

        try:
            res = fut.result()
            if isinstance(res, str) and res:
                with self._lock:
                    self._put_memo_locked(
                        self._lemma_trans_cache, self._lemma_trans_times, key, res,
                        self._translation_cache_max, self._translation_cache_ttl,
                    )
            return res if isinstance(res, str) else ""
        finally:
            with self._lock:
                if self._inflight_trans.get(key) is fut:
                    del self._inflight_trans[key]

    @operation_preferences
    def _execute_translate_lemma(
        self,
        lemma: str,
        source_lang: str = "en",
        target_lang: str = "ru",
        provider: Optional[str] = None,
        zid: Optional[str] = None,
        trace_id: Optional[str] = None,
    ) -> str:
        norm_lemma = (lemma or "").strip()
        norm_src = (source_lang or "en").strip()
        norm_tgt = (target_lang or "ru").strip()
        if self.translation_delay > 0:
            with self._pacing_lock:
                now = time.time()
                elapsed = now - self._last_request_time
                if elapsed < self.translation_delay:
                    time.sleep(self.translation_delay - elapsed)
                self._last_request_time = time.time()

        lemma_chain, _ = resolve_provider_chain(self.config, task_type='lemma') if self.config else (['google'], 'chain')
        prov = provider or (lemma_chain[0] if lemma_chain else 'google')
        res_dict = translate_lemmas_fast_path(
            [norm_lemma],
            norm_src,
            norm_tgt,
            self.config,
            self.resolved_paths,
            prov,
        )
        return res_dict.get(norm_lemma, "")

    def translate_lemmas_coalesced(
        self,
        lemmas: List[str],
        source_lang: str = "en",
        target_lang: str = "ru",
        provider: Optional[str] = None,
        zid: Optional[str] = None,
        trace_id: Optional[str] = None,
    ) -> Dict[str, str]:
        results: Dict[str, str] = {}
        missing_lemmas = []
        for l in lemmas:
            norm_l = (l or "").strip()
            if not norm_l:
                continue
            cached = self.get_cached_translation(norm_l, source_lang, target_lang)
            if cached is not None:
                results[norm_l] = cached
            else:
                missing_lemmas.append(norm_l)

        if not missing_lemmas:
            return results

        futures = {}
        for l in missing_lemmas:
            key = (l, source_lang, target_lang)
            with self._lock:
                cached = self._get_memo_locked(
                    self._lemma_trans_cache, self._lemma_trans_times, key, self._translation_cache_ttl
                )
                if cached is not None:
                    results[l] = cached
                    continue
                if key in self._inflight_trans:
                    futures[l] = self._inflight_trans[key]
                else:
                    fut = self._translation_executor.submit(
                        self._execute_translate_lemma,
                        l,
                        source_lang,
                        target_lang,
                        provider,
                        zid,
                        trace_id,
                    )
                    self._inflight_trans[key] = fut
                    futures[l] = fut

        for l, fut in futures.items():
            try:
                res = fut.result()
                if isinstance(res, str) and res:
                    results[l] = res
                    self.set_cached_translation(l, source_lang, target_lang, res)
            except Exception as e:
                logger.warning(f"Coalesced translation for lemma '{l}' failed: {e}")
            finally:
                key = (l, source_lang, target_lang)
                with self._lock:
                    if self._inflight_trans.get(key) is fut:
                        del self._inflight_trans[key]

        return results

    def enrich_lemma(
        self,
        lemma: str,
        language: str = "en",
        prompt_name: str = "",
        zid: Optional[str] = None,
        trace_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        norm_lemma = lemma.strip()
        norm_lang = (language or "en").strip()
        if not norm_lemma:
            return {}

        key = (norm_lemma, norm_lang)
        fut = None
        with self._lock:
            cached = self._get_memo_locked(
                self._cache, self._cache_times, key, self._enrichment_cache_ttl
            )
            if cached is not None:
                return dict(cached)
            if key in self._inflight_lemmas:
                fut = self._inflight_lemmas[key]
            else:
                fut = self._executor.submit(
                    self._execute_enrich_lemma,
                    norm_lemma,
                    norm_lang,
                    prompt_name,
                    zid,
                    trace_id,
                )
                self._inflight_lemmas[key] = fut

        try:
            res = fut.result()
            if isinstance(res, dict) and res:
                with self._lock:
                    self._put_memo_locked(
                        self._cache, self._cache_times, key, dict(res),
                        self._enrichment_cache_max, self._enrichment_cache_ttl,
                    )
            return dict(res) if isinstance(res, dict) else {}
        finally:
            with self._lock:
                if self._inflight_lemmas.get(key) is fut:
                    del self._inflight_lemmas[key]

    def _enrichment_role_columns(self) -> Dict[str, str]:
        """Resolve lemma and enrichment field names orthogonally from anki-mapping.ini."""
        defaults = {
            "lemma": "WordSource",
            "word_translation": "WordDestination",
            "ipa": "WordSourceIPA",
            "morphology": "WordSourceMorphologyAI",
            "pos": "WordSourcePOS",
            "gender": "WordSourceGender",
            "sentence_index": "SentenceSourceIndex",
        }
        mp = None
        if self.resolved_paths and self.resolved_paths.get("anki_mapping_file"):
            mp = Path(self.resolved_paths["anki_mapping_file"])
        elif self.config and hasattr(self.config, "get"):
            raw = self.config.get(SEC_SETTINGS, "anki_mapping_file", fallback="./anki-mapping.ini")
            mp = Path(raw) if raw else None
        if mp and mp.exists():
            mapping = _load_controller_mapping(mp)
            pool = list(mapping["fields"].keys()) if "fields" in mapping else []
            if "desk_columns" in mapping:
                pool.extend(mapping["desk_columns"].keys())
            roles = get_role_fields(mapping, pool)
            for role in defaults:
                if roles.get(role):
                    defaults[role] = roles[role]
        return defaults

    @operation_preferences
    def _execute_enrich_lemma(self, lemma, language='en', prompt_name='', zid=None, trace_id=None):
        if storage_backend_setting(self.config, self.resolved_paths) != 'sqlite':
            return self._execute_legacy_enrich_lemma(lemma, language, prompt_name, zid, trace_id)
        from kardenwort_enrichment import request_batch
        prompt = prompt_name or self.config.get(SEC_LANGUAGES, f'{language}_prompt', fallback='')
        cols = self._enrichment_role_columns()
        batch = [{'row_id': 0, cols['lemma']: lemma.strip()}]
        base_dir = self.resolved_paths.get('base_dir') if isinstance(self.resolved_paths, dict) else None
        try:
            result = request_batch(
                batch, prompt, language, self.config,
                query_intellifiller_server, zid, trace_id, roles=cols, base_dir=base_dir,
            )[0]
        except ValueError as exc:
            raise StructuredError(ErrorCode.DESK_FAILED, str(exc)) from exc
        with self._lock:
            self._put_memo_locked(
                self._cache, self._cache_times, (lemma.strip(), language), dict(result),
                self._enrichment_cache_max, self._enrichment_cache_ttl,
            )
        return result

    def _execute_legacy_enrich_lemma(
        self,
        lemma: str,
        language: str = "en",
        prompt_name: str = "",
        zid: Optional[str] = None,
        trace_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        norm_lemma = lemma.strip()
        lang = language or "en"
        prompt = prompt_name or (self.config.get(SEC_LANGUAGES, f"{lang}_prompt", fallback="") if self.config else "")
        cols = self._enrichment_role_columns()
        lemma_col = cols["lemma"]
        target_cols = (
            cols["word_translation"],
            cols["ipa"],
            cols["morphology"],
            cols["pos"],
            cols["gender"],
        )

        # 1. Try HTTP microservice if configured
        intellifiller_url = None
        if self.config:
            if self.config.has_section(SEC_SERVICES):
                intellifiller_url = self.config.get(SEC_SERVICES, 'intellifiller_server_url', fallback=None)
            elif self.config.has_section('services'):
                intellifiller_url = self.config.get('services', 'intellifiller_server_url', fallback=None)

        model = None
        base_url = None
        api_key = None
        temperature = None
        prompt_template = None
        timeout = 120
        if self.config and self.config.has_section("intellifiller"):
            model = self.config.get("intellifiller", "model", fallback=None)
            base_url = self.config.get("intellifiller", "base_url", fallback=None)
            temperature = self.config.get("intellifiller", "temperature", fallback=None)
            prompt_template = self.config.get("intellifiller", "prompt_template", fallback=None)
        base_dir = self.resolved_paths.get('base_dir') if isinstance(self.resolved_paths, dict) else None
        api_key = _secrets_store.resolve_secret(self.config, "intellifiller", "api_key", base_dir=base_dir) or None
        if self.config and hasattr(self.config, 'getint'):
            timeout = self.config.getint(SEC_TIMEOUTS, 'intellifiller_timeout', fallback=120)

        temp_val = float(temperature) if (temperature is not None and str(temperature).strip()) else None

        if intellifiller_url:
            try:
                batch_row: Dict[str, Any] = {"row_id": 0, lemma_col: norm_lemma}
                for col in target_cols:
                    batch_row[col] = ""
                resp = query_intellifiller_server(
                    rows=[batch_row],
                    prompt=prompt,
                    language=lang,
                    server_url=intellifiller_url,
                    zid=zid,
                    trace_id=trace_id,
                    timeout=float(timeout),
                    model=model,
                    base_url=base_url,
                    api_key=api_key,
                    temperature=temp_val,
                    prompt_template=prompt_template,
                )
                if resp and resp.get("status") == "success":
                    enriched = resp.get("enriched_rows", [])
                    if enriched:
                        item = enriched[0]
                        res = {}
                        for k in target_cols:
                            if k in item and item[k]:
                                res[k] = str(item[k]).strip()
                        with self._lock:
                            self._put_memo_locked(
                                self._cache, self._cache_times, (norm_lemma, lang), dict(res),
                                self._enrichment_cache_max, self._enrichment_cache_ttl,
                            )
                        return res
            except Exception as e:
                logger.warning(f"IntelliFiller HTTP query in EnrichmentQueue failed: {e}")

        # 2. Fallback to headless runner via ephemeral TSV
        import tempfile
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_tsv = Path(temp_dir) / f"{zid or 'enrich'}-ephemeral.tsv"
            headers = [lemma_col, *target_cols]
            rows = [[norm_lemma, *([""] * len(target_cols))]]
            save_tsv_rows_safely(temp_tsv, [f"# language={lang}"], headers, rows)

            success = run_headless_intellifiller(
                tsv_path=temp_tsv,
                prompt_name=prompt,
                config=self.config,
                resolved_paths=self.resolved_paths,
                selected_rows=[0],
                reprocess=True,
                zid=zid,
                trace_id=trace_id,
            )

            if success and temp_tsv.exists():
                _, updated_headers, updated_rows = load_tsv_rows(temp_tsv)
                if updated_rows:
                    urow = updated_rows[0]
                    res = {}
                    for field in target_cols:
                        if field in updated_headers:
                            c_idx = updated_headers.index(field)
                            if c_idx < len(urow) and urow[c_idx].strip():
                                res[field] = urow[c_idx].strip()
                    with self._lock:
                        self._put_memo_locked(
                            self._cache, self._cache_times, (norm_lemma, lang), dict(res),
                            self._enrichment_cache_max, self._enrichment_cache_ttl,
                        )
                    return res

        return {}

    def _has_active_batch_subscriber_locked(self, subscribers: List[Tuple[str, Optional[int]]]) -> bool:
        if self._shutting_down:
            return False
        return any(
            gen is None or self._progressive_generations.get(s_zid) == gen
            for s_zid, gen in subscribers
        )

    def _has_active_batch_subscriber(self, subscribers: List[Tuple[str, Optional[int]]]) -> bool:
        with self._lock:
            return self._has_active_batch_subscriber_locked(subscribers)

    def _retire_progressive_batch_locked(self, request_key: Any, future: Optional[concurrent.futures.Future]):
        if future is None:
            return
        entry = self._inflight_progressive_batches.get(request_key)
        if entry is not None and entry.future is future:
            del self._inflight_progressive_batches[request_key]
            self._prune_generations_locked()

    def _retire_progressive_batch(self, request_key: Any, future: Optional[concurrent.futures.Future]):
        with self._lock:
            self._retire_progressive_batch_locked(request_key, future)

    def _claim_batch_execution_or_retire(self, request_key: Any, holder: List[Optional[concurrent.futures.Future]], subscribers: List[Tuple[str, Optional[int]]]) -> bool:
        with self._lock:
            if self._has_active_batch_subscriber_locked(subscribers):
                return True
            self._retire_progressive_batch_locked(request_key, holder[0])
            return False

    def _acquire_progressive_batch_future(
        self, request_key, batch, prompt, language, config, session_zid, generation, zid, trace_id,
        roles=None, base_dir=None,
    ) -> concurrent.futures.Future:
        subscriber = (session_zid, generation)
        with self._lock:
            if self._shutting_down:
                raise RuntimeError("Controller enrichment queue has been shut down")
            existing = self._inflight_progressive_batches.get(request_key)
            if existing is not None and not existing.future.done():
                existing.subscribers.append(subscriber)
                return existing.future
            subscribers = [subscriber]
            holder: List[Optional[concurrent.futures.Future]] = [None]
            fut = self._executor.submit(
                self._execute_progressive_batch,
                request_key, holder, subscribers, batch, prompt, language, config, zid, trace_id, roles, base_dir,
            )
            holder[0] = fut
            self._inflight_progressive_batches[request_key] = _InFlightProgressiveBatch(fut, subscribers)
        fut.add_done_callback(lambda completed, key=request_key: self._retire_progressive_batch(key, completed))
        return fut

    def _execute_progressive_batch(
        self, request_key, holder, subscribers, batch, prompt, language, config, zid, trace_id,
        roles=None, base_dir=None,
    ) -> Dict[int, Dict[str, str]]:
        try:
            if not self._claim_batch_execution_or_retire(request_key, holder, subscribers):
                raise concurrent.futures.CancelledError("All progressive enrichment subscribers were superseded")
            effective_base_dir = (
                base_dir if base_dir is not None
                else (self.resolved_paths.get('base_dir') if isinstance(self.resolved_paths, dict) else None)
            )
            return _enrichment_core.request_batch(
                batch, prompt, language, config, _desk_module.query_intellifiller_server, zid, trace_id,
                roles=roles, base_dir=effective_base_dir,
            )
        finally:
            self._retire_progressive_batch(request_key, holder[0])

    def enrich_progressive_batch(
        self,
        request_key: Any,
        batch: List[Dict[str, Any]],
        prompt: str,
        language: str,
        config: Any,
        session_zid: str,
        generation: Optional[int],
        zid: Optional[str] = None,
        trace_id: Optional[str] = None,
        roles: Optional[Dict[str, str]] = None,
        base_dir: Any = None,
    ) -> Dict[int, Dict[str, str]]:
        future = self._acquire_progressive_batch_future(
            request_key, batch, prompt, language, config, session_zid, generation, zid, trace_id,
            roles=roles, base_dir=base_dir,
        )
        return future.result()

    def enqueue_progressive_task(
        self,
        session_zid: str,
        arbiter: Any,
        language: str = "en",
        target_lang: str = "ru",
        text_mode: str = "single",
        prompt_name: str = "",
        skip_intellifiller: bool = False,
        zid: Optional[str] = None,
        trace_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            if self._shutting_down:
                raise RuntimeError("Controller enrichment queue has been shut down")
            if session_zid in self._active_progressive_sessions:
                existing_fut = self._active_progressive_sessions[session_zid]
                if not existing_fut.done():
                    return {"status": "in_progress", "session_zid": session_zid}

            generation = self._progressive_generations.get(session_zid, 0) + 1
            self._progressive_generations[session_zid] = generation
            fut = self._progressive_executor.submit(
                self._execute_progressive_task,
                session_zid,
                arbiter,
                language,
                target_lang,
                text_mode,
                prompt_name,
                skip_intellifiller,
                zid,
                trace_id,
                generation,
            )
            self._active_progressive_sessions[session_zid] = fut
        fut.add_done_callback(lambda completed: self._finish_progressive_task(session_zid, completed))
        return {"status": "queued", "session_zid": session_zid}

    def _is_failure_tracked_locked(self, error: BaseException) -> bool:
        return any(existing is error for existing in self._unobserved_progressive_failures) or any(
            existing is error for existing in self._acknowledged_failures
        )

    def _finish_progressive_task(self, session_zid, future):
        error = None if future.cancelled() else future.exception()
        with self._lock:
            if error is not None and not self._is_failure_tracked_locked(error):
                self._unobserved_progressive_failures.append(error)
            if self._active_progressive_sessions.get(session_zid) is future:
                del self._active_progressive_sessions[session_zid]
            self._prune_generations_locked()

    def _collect_wordfill_row_updates(self, row, headers, role_fields, match, existing_provenance=None):
        patch = progressive.wordfill_patch(
            row, headers, role_fields, match, is_failure=is_stored_translation_failure,
            provenance=match.get('_provenance'), existing_provenance=existing_provenance,
        )
        for field, index, value in patch:
            self._apply_wordfill_cell(row, index, value)
        return {field: value for field, _, value in patch}

    @staticmethod
    def _apply_wordfill_cell(row, index, value):
        if index < 0:
            return
        row.extend([''] * max(0, index + 1 - len(row)))
        row[index] = value

    def _wordfill_row(self, row, headers, roles, lemma_column, translation_column, language, config, path,
                      existing_provenance=None):
        if not progressive.eligible_wordfill(
            row, lemma_column, translation_column, is_unfinished=is_unfinished_translation
        ):
            return {}
        lemma_val = row[lemma_column].strip()
        match = find_wordfill_match(lemma_val, language, config, exclude_path=path)
        if not match:
            return {}
        if is_blended_wordfill_match_for_single_occurrence(row, headers, roles, lemma_val, match):
            return {}
        updates = self._collect_wordfill_row_updates(
            row, headers, roles, match, existing_provenance=existing_provenance
        )
        apply_wordfill_to_rows([row], headers, match)
        return updates

    @staticmethod
    def _lookup_wordfill_prior(prior_map, key):
        return prior_map.get(tuple(map(str, key))) or prior_map.get((str(key[0]), str(key[1])))

    @staticmethod
    def _build_wordfill_update_item(sentence, token, lemma_val, values):
        item = dict(sentence_index=sentence, token_order=token, updates=values)
        if lemma_val:
            item['target_lemma'] = lemma_val
        return item

    def _wordfill_updates(self, rows, headers, roles, columns, language, config, path, keys,
                          existing_provenances=None):
        updates = []
        prior_map = existing_provenances or {}
        col_lemma = columns[0]
        for index, row in enumerate(rows):
            key = keys[index]
            lemma_val = row[col_lemma].strip() if 0 <= col_lemma < len(row) else ''
            existing = self._lookup_wordfill_prior(prior_map, key)
            values = self._wordfill_row(
                row, headers, roles, *columns, language, config, path, existing_provenance=existing
            )
            if values:
                updates.append(self._build_wordfill_update_item(key[0], key[1], lemma_val, values))
        return updates

    @staticmethod
    def _existing_wordfill_provenances(storage_adapter, session_zid, is_sqlite):
        if is_sqlite and hasattr(storage_adapter, 'db'):
            return reword_query_provenances(storage_adapter, session_zid)
        return {}

    def _wordfill_stage_config(self, arbiter, target_language=None):
        config = getattr(arbiter, 'wordfill_cfg', None) or resolve_wordfill_config(self.config, self.resolved_paths)
        if not config or not config.get('enabled', False):
            return None
        return dict(config, target_language=target_language) if target_language else config

    def _wordfill_stage_blocked(self, storage_adapter, session_zid, is_sqlite, generation) -> bool:
        if self._is_progressive_superseded(session_zid, generation):
            return True
        return bool(is_sqlite and not _sqlite_session_active(storage_adapter, session_zid))

    @staticmethod
    def _wordfill_occurrence_keys(occurrence_keys, data_rows, is_sqlite):
        return occurrence_keys if is_sqlite else list(zip([0] * len(data_rows), range(len(data_rows))))

    def _run_wordfill_stage(self, arbiter, storage_adapter, session_zid, req_zid, is_sqlite,
                            data_rows, headers, role_fields, occurrence_keys, col_lemma,
                            col_word_dest, sess_lang, tsv_path, comments, generation=None, target_language=None):
        config = self._wordfill_stage_config(arbiter, target_language)
        if not config or self._wordfill_stage_blocked(storage_adapter, session_zid, is_sqlite, generation):
            return [], {}
        keys = self._wordfill_occurrence_keys(occurrence_keys, data_rows, is_sqlite)
        existing_provenances = self._existing_wordfill_provenances(storage_adapter, session_zid, is_sqlite)
        staged_rows = [list(r) for r in data_rows]
        updates = self._wordfill_updates(
            staged_rows, headers, role_fields, (col_lemma, col_word_dest),
            sess_lang, config, tsv_path, keys, existing_provenances=existing_provenances,
        )
        if not updates or self._wordfill_stage_blocked(storage_adapter, session_zid, is_sqlite, generation):
            return [], existing_provenances
        persisted = self._persist_wordfill_updates(
            storage_adapter, session_zid, req_zid, is_sqlite,
            tsv_path, comments, headers, staged_rows, updates,
            is_superseded=lambda: self._wordfill_stage_blocked(storage_adapter, session_zid, is_sqlite, generation),
        )
        if not persisted:
            return [], existing_provenances
        data_rows[:] = staged_rows
        return updates, existing_provenances

    @staticmethod
    def _wordfill_superseded(is_superseded) -> bool:
        return bool(is_superseded is not None and is_superseded())

    @classmethod
    def _persist_wordfill_sqlite_tx(cls, db, session_zid, zid, updates, is_superseded=None) -> bool:
        with db.transaction(zid=zid) as conn:
            active = conn.execute(
                'SELECT 1 FROM sessions WHERE zid = ? AND deleted_at IS NULL',
                (session_zid,),
            ).fetchone()
            if active is None or cls._wordfill_superseded(is_superseded):
                return False
            db.batch_update_words(session_zid, updates, zid=zid, connection=conn)
        return True

    @classmethod
    def _persist_wordfill_sqlite(cls, adapter, session_zid, zid, updates, is_superseded=None) -> bool:
        db = getattr(adapter, 'db', None)
        if db is not None and hasattr(db, 'transaction'):
            return cls._persist_wordfill_sqlite_tx(db, session_zid, zid, updates, is_superseded)
        if not _sqlite_session_active(adapter, session_zid) or cls._wordfill_superseded(is_superseded):
            return False
        adapter.batch_update_words(session_zid=session_zid, updates_list=updates, zid=zid)
        return True

    @classmethod
    def _persist_wordfill_updates(cls, adapter, session_zid, zid, sqlite, path, comments, headers, rows, updates,
                                  is_superseded=None):
        if sqlite:
            return cls._persist_wordfill_sqlite(adapter, session_zid, zid, updates, is_superseded)
        if cls._wordfill_superseded(is_superseded):
            return False
        with adapter.file_lock(path):
            adapter.save_tsv_rows_safely(path, comments, headers, rows)
        return True

    def _is_progressive_superseded(self, session_zid: str, generation: Optional[int]) -> bool:
        if generation is None:
            return False
        with self._lock:
            return self._progressive_generations.get(session_zid) != generation

    def _publish_progressive_final_state(self, arbiter, storage_adapter, session_zid, is_sqlite,
            tsv_path, sess_lang, headers, data_rows, role_fields, mapping, active_text_prov,
            worker_error, eff_trace_id, sess_row_provs, generation):
        request = progressive.CompletionRequest(session_zid, sess_lang, is_sqlite, tsv_path,
            mapping, headers, data_rows, role_fields, active_text_prov, worker_error,
            eff_trace_id, sess_row_provs, generation)
        self._complete_progressive_task(arbiter, storage_adapter, request)

    def _emit_fallback_failed_completion(self, arbiter, adapter, request):
        fallback_event = progressive.finished_event({}, '', {}, request.error)
        if request.path and request.rows and request.headers:
            safe_write_update_js(
                request.path, request.rows, request.headers, request.roles,
                stage='finished', status='failed', error=request.error,
                zid=request.session_zid, trace_id=request.trace_id,
                config=self.config, resolved_paths=self.resolved_paths,
                storage_adapter=adapter, emit_controller=False,
            )
        arbiter.emit_event(request.session_zid, fallback_event)

    def _complete_progressive_task(self, arbiter, adapter, request):
        status_error = self._record_completion_status(adapter, request)
        publication_error = None
        try:
            self._publish_current_completion(arbiter, adapter, request)
        except Exception as error:
            publication_error = error
            if request.error is not None:
                try:
                    self._emit_fallback_failed_completion(arbiter, adapter, request)
                except Exception as fb_err:
                    logger.warning(
                        "Fallback progressive failure event emission failed for %s (%s)",
                        request.session_zid,
                        type(fb_err).__name__,
                    )
        raise_progressive_finalization_errors(status_error, publication_error)

    def _record_completion_status(self, adapter, request):
        if not request.sqlite:
            return None
        try:
            with adapter.db.get_connection() as connection:
                with self._lock:
                    if request.generation is None or self._progressive_generations.get(request.session_zid) == request.generation:
                        self._persist_completion_status(adapter, request, connection)
        except Exception as error:
            return error
        return None

    def _publish_current_completion(self, arbiter, adapter, request):
        for _ in range(3):
            if self._is_progressive_superseded(request.session_zid, request.generation):
                return
            snapshot = self._completion_snapshot(arbiter, adapter, request)
            outcome = self._accept_completion(arbiter, adapter, request, snapshot)
            if outcome != 'changed':
                return
        self._reject_unstable_completion(adapter, request)

    def _reject_unstable_completion(self, adapter, request):
        error = StructuredError(ErrorCode.DESK_FAILED, 'Completion changed during publication', details=dict(
            committed=True, session_zid=request.session_zid,
            recovery_url=f'/session/status?zid={request.session_zid}&committed=1'))
        status_error = None
        try:
            with adapter.db.get_connection() as connection:
                with self._lock:
                    self._mark_unstable_completion_locked(adapter, request, connection)
        except Exception as failure:
            status_error = failure
        raise_progressive_finalization_errors(status_error, error)

    def _mark_unstable_completion_locked(self, adapter, request, connection):
        if request.generation is None or self._progressive_generations.get(request.session_zid) == request.generation:
            adapter.db.set_worker_status(request.session_zid, 'failed',
                finished_at=datetime.now(timezone.utc).isoformat(), connection=connection)

    def _completion_snapshot(self, arbiter, adapter, request):
        if not request.sqlite:
            return self._legacy_completion_snapshot(arbiter, request)
        restored = self._restore_completion(adapter, request.session_zid)
        if restored is None:
            return self._deleted_completion_snapshot(request)
        return self._sqlite_completion_snapshot(restored, request)

    @staticmethod
    def _restore_completion(adapter, zid):
        try:
            return adapter.restore_session(zid)
        except StructuredError as error:
            if error.error_code != ErrorCode.NOT_FOUND:
                raise
            return None

    @staticmethod
    def _deleted_completion_snapshot(request):
        error = request.error or dict(code='ERR_SESSION_DELETED',
            message=f'Session {request.session_zid} was deleted before completion',
            provider='controller', details={})
        event = progressive.finished_event({}, '', {}, error)
        return progressive.CompletionSnapshot(None, [], [], {}, {}, event)

    def _sqlite_completion_snapshot(self, restored, request):
        headers, rows = reword.restored_manifest_rows(restored)
        roles = get_role_fields(request.mapping, headers) if request.mapping else request.roles
        rows = sort_session_data_rows(rows, headers, request.language, self.config,
            self.resolved_paths, role_fields=roles)
        metadata = restored_occurrence_metadata(restored)
        keys = reword.row_keys(rows, headers, roles.get('sentence_index', 'SentenceSourceIndex'), min_sentence=0)
        provenances = progressive.indexed_provenances(keys, metadata['occurrence_provenances'])
        structured = format_update_rows_dict(rows, headers, roles, row_provenances=provenances, **metadata)
        sentences = progressive.sentence_projection(restored.get('sentences') or [])
        provenance = progressive.text_provenance(sentences, request.text_provenance)
        translated_text = progressive.completion_translated_text(restored, sentences)
        event = progressive.finished_event(structured, canonical_sqlite_fingerprint(restored),
            provenances, request.error, sentences, provenance, translated_text=translated_text)
        return progressive.CompletionSnapshot(restored, headers, rows, roles, metadata, event)

    def _legacy_completion_snapshot(self, arbiter, request):
        with arbiter._lock:
            memo = dict(arbiter.sessions.get(request.session_zid, {}))
        provenances = dict(memo.get('row_provenances') or request.provenances)
        rows = sort_session_data_rows([list(row) for row in request.rows], request.headers,
            request.language, self.config, self.resolved_paths, role_fields=request.roles)
        structured = format_update_rows_dict(rows, request.headers, request.roles, row_provenances=provenances)
        translated_text = progressive.completion_translated_text(
            None,
            memo.get('sentences'),
            memo.get('translatedText') or memo.get('translated_text') or '',
        )
        event = progressive.finished_event(structured, compute_content_fingerprint(rows), provenances,
            request.error, memo.get('sentences'), request.text_provenance, translated_text=translated_text)
        return progressive.CompletionSnapshot({}, request.headers, rows, request.roles, {}, event)

    def _accept_completion(self, arbiter, adapter, request, snapshot):
        if not request.sqlite:
            return self._publish_completion_locked(arbiter, adapter, request, snapshot)
        with adapter.db.get_connection() as connection:
            current = adapter.db.get_session_bundle(request.session_zid, connection=connection)
            if progressive.source_facts(current) != progressive.source_facts(snapshot.restored):
                return 'changed'
            return self._publish_completion_locked(arbiter, adapter, request, snapshot)

    def _publish_completion_locked(self, arbiter, adapter, request, snapshot):
        # Lock order: SQLite writer (when applicable), queue generation, arbiter cache, dispatcher.
        with self._lock:
            if request.generation is not None and self._progressive_generations.get(request.session_zid) != request.generation:
                return 'superseded'
            with arbiter._lock:
                self._finish_completion_locked(arbiter, adapter, request, snapshot)
        return 'published'

    @staticmethod
    def _persist_completion_status(adapter, request, connection):
        active = connection.execute('SELECT 1 FROM sessions WHERE zid = ? AND deleted_at IS NULL',
            (request.session_zid,)).fetchone()
        adapter.db.set_worker_status(request.session_zid,
            'failed' if request.error or active is None else 'finished',
            finished_at=datetime.now(timezone.utc).isoformat(), connection=connection)

    def _finish_completion_locked(self, arbiter, adapter, request, snapshot):
        self._cache_completion_locked(arbiter, request.session_zid, snapshot)
        delivery_error = None
        try:
            self._deliver_completion(arbiter, adapter, request, snapshot)
        except Exception as error:
            delivery_error = progressive_delivery_failure(error, request.session_zid,
                snapshot.event['fingerprint'], snapshot.event['error'] is None)
        else:
            if snapshot.event['error']:
                self._acknowledged_failures.append(dict(snapshot.event['error']))
        raise_progressive_finalization_errors(None, delivery_error)

    @staticmethod
    def _cache_completion_locked(arbiter, zid, snapshot):
        if snapshot.restored is None:
            _evict_arbiter_session_locked(arbiter, zid)
        elif zid in arbiter.sessions:
            arbiter.sessions[zid].update(progressive.cache_projection(snapshot))
            _bump_arbiter_revision_locked(arbiter, zid)

    def _deliver_completion(self, arbiter, adapter, request, snapshot):
        if request.path and snapshot.rows and snapshot.headers:
            self._write_completion_update(adapter, request, snapshot)
        arbiter.emit_event(request.session_zid, snapshot.event)

    def _write_completion_update(self, adapter, request, snapshot):
        event = snapshot.event
        precomputed_text = None
        precomputed_sentences = None
        if request.sqlite:
            precomputed_text = (
                snapshot.restored.get('sentence_translation', '')
                if isinstance(snapshot.restored, dict)
                else ''
            )
            precomputed_sentences = event.get('sentences', [])
        safe_write_update_js(request.path, snapshot.rows, snapshot.headers, snapshot.roles,
            stage='finished', status=event['status'], error=event['error'], zid=request.session_zid,
            trace_id=request.trace_id, translated_text=precomputed_text, sentences=precomputed_sentences,
            text_provenance=event.get('text_provenance'),
            row_provenances=event['row_provenances'], config=self.config,
            resolved_paths=self.resolved_paths, storage_adapter=adapter,
            emit_controller=False, **snapshot.metadata)

    @staticmethod
    def _arbiter_retext_gate(arbiter, session_zid):
        gate = getattr(arbiter, '_retext_commit_gate', None)
        return gate(session_zid) if callable(gate) else nullcontext()

    def _persist_progressive_sentences_guarded(
        self, arbiter, adapter, session_zid, is_sqlite, raw, prov, req_zid, generation
    ):
        with self._arbiter_retext_gate(arbiter, session_zid):
            if self._is_progressive_superseded(session_zid, generation):
                return None, set(), None, None, True
            if is_sqlite and isinstance(raw, dict):
                committed, persist_err = _persist_sqlite_sentences(adapter, session_zid, raw, prov, req_zid)
                return raw, committed, prov, persist_err, False
            return raw, set(), prov, None, False

    def _translate_and_persist_sentences(self, adapter, session_zid, is_sqlite, text, sess_lang,
                                         sess_target, text_mode, provider, req_zid, eff_trace_id, generation,
                                         arbiter=None):
        try:
            raw = translate_source_text(
                text, sess_lang, sess_target, text_mode, self.config, self.resolved_paths,
                provider, zid=req_zid, trace_id=eff_trace_id,
            )
        except Exception as text_err:
            logger.warning(f"Sentence translation error in progressive queue for {session_zid}: {text_err}")
            if self._is_progressive_superseded(session_zid, generation):
                return None, set(), None, None, True
            stage_err = progressive.sentence_stage_error(text_err, provider=provider)
            partial = getattr(text_err, 'partial_dict', None)
            with self._arbiter_retext_gate(arbiter, session_zid):
                if self._is_progressive_superseded(session_zid, generation):
                    return None, set(), None, None, True
                return self._persist_partial_sentences(adapter, session_zid, is_sqlite, partial, provider, req_zid, stage_err)
        prov = getattr(raw, "provenance", f"live:{provider}")
        return self._persist_progressive_sentences_guarded(
            arbiter, adapter, session_zid, is_sqlite, raw, prov, req_zid, generation
        )

    @staticmethod
    def _persist_partial_sentences(adapter, session_zid, is_sqlite, partial, provider, req_zid, stage_err):
        if not isinstance(partial, dict):
            return None, set(), None, stage_err, False
        prov = getattr(partial, 'provenance', f"live:{provider}")
        if not is_sqlite:
            return partial, set(), prov, stage_err, False
        try:
            committed, persist_err = _persist_sqlite_sentences(adapter, session_zid, partial, prov, req_zid)
        except Exception as exc:
            persist_err = progressive.sentence_stage_error(exc, provider='storage', code='ERR_SENTENCE_PERSISTENCE_FAILED')
            committed = set()
        return partial, committed, prov, progressive.combine_worker_errors(stage_err, persist_err), False

    def _read_committed_sqlite_sentences(self, adapter, session_zid, raw, committed_indices, fallback_prov):
        if not hasattr(adapter, 'db'):
            return progressive.committed_entries_summary(raw, committed_indices, fallback_prov)
        db_sents = adapter.db.get_sentences_by_session(session_zid) or []
        return (
            progressive.sentence_summary_rows(db_sents),
            progressive.committed_translation_map(db_sents),
            progressive.text_provenance(db_sents, None),
        )

    def _persist_tsv_sentence_stage_guarded(
        self, arbiter, session_zid, generation, text, text_mode,
        data_rows, col_idx, col_dest, raw, tsv_path, comments, headers,
    ) -> Tuple[bool, Optional[Dict[str, Any]]]:
        with self._arbiter_retext_gate(arbiter, session_zid):
            if self._is_progressive_superseded(session_zid, generation):
                return True, None
            try:
                resolve_translations(
                    text, text_mode, data_rows, col_idx, col_dest, raw,
                    tsv_path, comments, headers, persist=True, return_single=False,
                )
            except Exception as exc:
                err = progressive.sentence_stage_error(exc, provider='storage', code='ERR_SENTENCE_PERSISTENCE_FAILED')
                return False, err
        return False, None

    def _materialize_sentence_stage(self, adapter, session_zid, is_sqlite, raw, committed_indices,
                                    fallback_prov, text, text_mode, data_rows, col_idx, col_dest,
                                    tsv_path, comments, headers, arbiter=None, generation=None):
        if is_sqlite:
            sentences, committed_map, committed_prov = self._read_committed_sqlite_sentences(
                adapter, session_zid, raw, committed_indices, fallback_prov
            )
            resolve_translations(
                text, text_mode, data_rows, col_idx, col_dest, committed_map,
                tsv_path, comments, headers, persist=False, return_single=False,
            )
            html_out = format_translated_html(committed_map, text_mode=text_mode, text=text, config=self.config) if committed_map else ""
            return sentences, committed_map, committed_prov, html_out, None
        if raw is None:
            return [], {}, None, "", None
        superseded, persist_err = self._persist_tsv_sentence_stage_guarded(
            arbiter, session_zid, generation, text, text_mode,
            data_rows, col_idx, col_dest, raw, tsv_path, comments, headers,
        )
        if superseded or persist_err is not None:
            return [], {}, None, "", persist_err
        entries = progressive.sentence_entries(raw)
        sentences = [{"sentence_index": i, "sentence_source": "", "sentence_destination": v.strip()} for _, i, v in entries]
        html_out = format_translated_html(raw, text_mode=text_mode, text=text, config=self.config)
        return sentences, raw, fallback_prov, html_out, None

    def _cache_sentence_stage(self, arbiter, session_zid, data_rows, new_fp, committed_map,
                              sentences_list, committed_prov, eff_tp_name, generation):
        with self._lock:
            if generation is not None and self._progressive_generations.get(session_zid) != generation:
                return False
            with arbiter._lock:
                sess = arbiter.sessions.get(session_zid)
                if sess is not None:
                    sess["data_rows"] = data_rows
                    sess["fingerprint"] = new_fp
                    sess["sentences"] = sentences_list
                    sess["sentence_translation"] = committed_map or None
                    sess["text_provenance"] = committed_prov
                    sess["textProvenance"] = committed_prov
                    if committed_map:
                        sess["active_text_provider"] = eff_tp_name
                        sess["active_provider"] = eff_tp_name
                    _bump_arbiter_revision_locked(arbiter, session_zid)
        return True

    def _emit_translated_text_stage(self, arbiter, adapter, session_zid, tsv_path, data_rows, headers,
                                    role_fields, sess_lang, eff_trace_id, new_fp, translated_html,
                                    sentences_list, stage_err, eff_tp_name, committed_prov):
        sorted_rows = sort_session_data_rows(data_rows, headers, sess_lang, self.config, self.resolved_paths, role_fields=role_fields)
        structured_rows = format_update_rows_dict(sorted_rows, headers, role_fields)
        pub_provider = eff_tp_name if stage_err is None else None
        event = progressive.translated_text_event(
            structured_rows, new_fp, translated_html, sentences_list, stage_err,
            provider=pub_provider, provenance=committed_prov,
        )
        if hasattr(arbiter, 'get_retext_seq'):
            event['retext_seq'] = arbiter.get_retext_seq(session_zid)
        safe_write_update_js(
            tsv_path, sorted_rows, headers, role_fields, stage="translated_text", status=event["status"],
            error=stage_err, zid=session_zid, trace_id=eff_trace_id, translated_text=translated_html,
            text_translation_status=event["text_translation_status"],
            text_translation_failed=event["text_translation_failed"],
            text_provenance=committed_prov, sentences=sentences_list, provider=pub_provider,
            config=self.config, resolved_paths=self.resolved_paths, storage_adapter=adapter,
            emit_controller=False,
        )
        arbiter.emit_event(session_zid, event)

    def _run_sentence_stage(self, arbiter, adapter, session_zid, is_sqlite, text, sess_lang, sess_target,
                            text_mode, data_rows, headers, role_fields, col_idx, col_dest, tsv_path,
                            comments, req_zid, eff_trace_id, generation):
        text_chain, _ = resolve_provider_chain(self.config, task_type='text') if self.config else (['google'], 'chain')
        main_text_provider = text_chain[0] if text_chain else 'google'
        arbiter.emit_event(session_zid, {
            "type": "stage", "stage": "text_translation", "status": "in_progress", "provider": main_text_provider,
        })
        raw, committed_indices, fallback_prov, stage_err, superseded = self._translate_and_persist_sentences(
            adapter, session_zid, is_sqlite, text, sess_lang, sess_target, text_mode,
            main_text_provider, req_zid, eff_trace_id, generation, arbiter=arbiter,
        )
        if superseded:
            return None, None, True
        sentences_list, committed_map, committed_prov, translated_html, mat_err = self._materialize_sentence_stage(
            adapter, session_zid, is_sqlite, raw, committed_indices, fallback_prov,
            text, text_mode, data_rows, col_idx, col_dest, tsv_path, comments, headers,
            arbiter=arbiter, generation=generation,
        )
        stage_err = progressive.combine_worker_errors(stage_err, mat_err)
        eff_tp_name = str(committed_prov)[5:].strip().lower() if committed_prov and str(committed_prov).startswith("live:") else main_text_provider
        new_fp = _session_fingerprint(adapter, session_zid, data_rows, headers, role_fields)
        if not self._cache_sentence_stage(
            arbiter, session_zid, data_rows, new_fp, committed_map, sentences_list, committed_prov, eff_tp_name, generation
        ):
            return None, None, True
        self._emit_translated_text_stage(
            arbiter, adapter, session_zid, tsv_path, data_rows, headers, role_fields, sess_lang,
            eff_trace_id, new_fp, translated_html, sentences_list, stage_err, eff_tp_name, committed_prov,
        )
        return stage_err, committed_prov, False

    @staticmethod
    def _heartbeat_lemma_worker(storage_adapter: Any, session_zid: str, is_sqlite: bool):
        if is_sqlite and hasattr(storage_adapter, 'db'):
            try:
                storage_adapter.db.update_worker_heartbeat(session_zid, heartbeat_at=datetime.now(timezone.utc).isoformat())
            except Exception as exc:
                logger.debug("Lemma worker heartbeat update failed for session %s: %s", session_zid, exc)

    def _translate_single_lemma_chunk(self, chunk: List[str], sess_lang: str, sess_target: str,
                                      active_prov: str, session_zid: str) -> Tuple[Any, Optional[str], Optional[Dict[str, Any]]]:
        try:
            chunk_trans = translate_lemmas_fast_path(
                chunk,
                source=sess_lang,
                target=sess_target,
                config=self.config,
                resolved_paths=self.resolved_paths,
                provider=active_prov,
                zid=session_zid,
            )
            validated = reword.fast_provider_results(chunk, chunk_trans)
            return validated, getattr(chunk_trans, 'provenance', None), None
        except Exception as exc:
            logger.warning(f"Lemma batch translation failed for session {session_zid}: {exc}")
            return None, None, progressive.lemma_stage_error(exc, provider=active_prov, failed_lemmas=chunk)

    def _cache_active_lemma_provider(self, arbiter: Any, session_zid: str, provider: str, generation: Optional[int]) -> bool:
        with self._lock:
            if generation is not None and self._progressive_generations.get(session_zid) != generation:
                return False
            with arbiter._lock:
                sess = arbiter.sessions.get(session_zid)
                if sess is not None:
                    sess["active_lemma_provider"] = provider
                    sess["active_provider"] = provider
        return True

    def _update_active_lemma_provider(self, arbiter: Any, session_zid: str, raw_prov: Optional[str],
                                      active_prov: str, generation: Optional[int]) -> Tuple[str, str, bool]:
        chunk_prov = raw_prov or f"live:{active_prov}"
        cand = chunk_prov.split(':', 1)[1] if ':' in str(chunk_prov) else str(chunk_prov)
        if not (cand and cand != active_prov):
            return chunk_prov, active_prov, False
        if not self._cache_active_lemma_provider(arbiter, session_zid, cand, generation):
            return chunk_prov, active_prov, True
        arbiter.emit_event(session_zid, {
            "type": "stage",
            "stage": "lemma_translation",
            "status": "in_progress",
            "provider": cand,
            "active_lemma_provider": cand,
            "active_provider": cand,
        })
        return chunk_prov, cand, False

    @staticmethod
    def _persist_lemma_chunk_storage(storage_adapter: Any, session_zid: str, req_zid: str, is_sqlite: bool,
                                     sqlite_updates: List[Dict[str, Any]], data_rows: List[List[str]],
                                     patches: List[Any], col_word_dest: int, tsv_path: Any,
                                     comments: Any, headers: List[str]):
        if is_sqlite:
            if not _sqlite_session_active(storage_adapter, session_zid):
                raise StructuredError(ErrorCode.NOT_FOUND, f"Session {session_zid} was deleted before word batch commit")
            if sqlite_updates:
                try:
                    updated = storage_adapter.batch_update_words(
                        session_zid=session_zid, updates_list=sqlite_updates, zid=req_zid
                    )
                except (StructuredError, QuerySecurityError) as exc:
                    if getattr(exc, "error_code", None) in (ErrorCode.ROW_STALE, "ROW_STALE"):
                        raise StructuredError(
                            ErrorCode.NOT_FOUND, f"Session {session_zid} was deleted during word batch commit"
                        ) from exc
                    raise
                if updated == 0 and not _sqlite_session_active(storage_adapter, session_zid):
                    raise StructuredError(ErrorCode.NOT_FOUND, f"Session {session_zid} was deleted during word batch commit")
            return
        candidate_rows = progressive.build_candidate_rows(data_rows, patches, col_word_dest)
        with storage_adapter.file_lock(tsv_path):
            storage_adapter.save_tsv_rows_safely(tsv_path, comments, headers, candidate_rows)

    def _cache_committed_lemma_chunk(self, arbiter: Any, session_zid: str, data_rows: List[List[str]],
                                     patches: List[Any], col_word_dest: int, col_token_order: int,
                                     chunk_prov: str, sess_row_provs: Dict[Any, str],
                                     occurrence_provs: Dict[Any, str], generation: Optional[int]) -> bool:
        with self._lock:
            if generation is not None and self._progressive_generations.get(session_zid) != generation:
                return False
            with arbiter._lock:
                progressive.apply_committed_chunk_patches(
                    data_rows, patches, col_word_dest, col_token_order,
                    chunk_prov, sess_row_provs, occurrence_provs=occurrence_provs,
                )
                sess = arbiter.sessions.get(session_zid)
                if sess is not None:
                    sess["row_provenances"] = dict(sess_row_provs)
                    sess["data_rows"] = data_rows
                    _bump_arbiter_revision_locked(arbiter, session_zid)
        return True

    def _commit_single_lemma_chunk(self, arbiter: Any, storage_adapter: Any, session_zid: str, req_zid: str,
                                   is_sqlite: bool, data_rows: List[List[str]], col_lemma: int, col_word_dest: int,
                                   col_token_order: int, occurrence_keys: Any, chunk_trans: Any, chunk_prov: str,
                                   sess_row_provs: Dict[Any, str], occurrence_provs: Dict[Any, str],
                                   tsv_path: Any, comments: Any, headers: List[str], sess_lang: str,
                                   generation: Optional[int]) -> Tuple[Optional[Dict[str, Any]], bool]:
        patches, sqlite_updates = progressive.plan_chunk_word_updates(
            data_rows, col_lemma, col_word_dest, occurrence_keys, chunk_trans, chunk_prov, is_sqlite,
        )
        try:
            self._persist_lemma_chunk_storage(
                storage_adapter, session_zid, req_zid, is_sqlite,
                sqlite_updates, data_rows, patches, col_word_dest, tsv_path, comments, headers,
            )
        except Exception as exc:
            logger.warning(f"Lemma batch persistence failed for session {session_zid}: {exc}")
            err = progressive.lemma_stage_error(
                exc, provider='storage', failed_lemmas=list(chunk_trans.keys()),
                code='ERR_TRANSLATION_PERSISTENCE_FAILED',
            )
            return err, False
        if not self._cache_committed_lemma_chunk(
            arbiter, session_zid, data_rows, patches, col_word_dest, col_token_order,
            chunk_prov, sess_row_provs, occurrence_provs, generation,
        ):
            return None, True
        arbiter.propagate_translations_to_siblings(
            chunk_trans, exclude_session_zid=session_zid, language=sess_lang,
            lemma_provenances={lemma: chunk_prov for lemma in chunk_trans},
        )
        return None, False

    def _build_lemma_chunks(self, lemmas: List[str]) -> List[List[str]]:
        chunk_size = 15
        if self.config and hasattr(self.config, 'getint'):
            chunk_size = self.config.getint(SEC_TRANSLATION, 'lemma_batch_size', fallback=15)
        if chunk_size <= 0:
            return [list(lemmas)]
        return [lemmas[i:i + chunk_size] for i in range(0, len(lemmas), chunk_size)]

    def _collect_untranslated_lemmas(self, data_rows: List[List[str]], col_lemma: int, col_word_dest: int) -> List[str]:
        if col_lemma < 0:
            return []
        lemmas = progressive.extract_untranslated_lemmas(data_rows, col_lemma, col_word_dest)
        trans_order = (self.config.get(SEC_TRANSLATION, 'translation_order', fallback='top_to_bottom') if self.config else 'top_to_bottom').strip().lower()
        if trans_order == 'bottom_to_top':
            lemmas.reverse()
        return lemmas

    def _cache_translated_stage(self, arbiter: Any, session_zid: str, data_rows: List[List[str]],
                                new_fp: str, sess_row_provs: Dict[Any, str],
                                active_text_prov: Optional[str], generation: Optional[int]) -> bool:
        with self._lock:
            if generation is not None and self._progressive_generations.get(session_zid) != generation:
                return False
            with arbiter._lock:
                sess = arbiter.sessions.get(session_zid)
                if sess is not None:
                    sess["data_rows"] = data_rows
                    sess["fingerprint"] = new_fp
                    sess["row_provenances"] = dict(sess_row_provs)
                    if active_text_prov:
                        sess["text_provenance"] = active_text_prov
                        sess["textProvenance"] = active_text_prov
                    _bump_arbiter_revision_locked(arbiter, session_zid)
        return True

    def _emit_translated_stage(self, arbiter: Any, storage_adapter: Any, session_zid: str, tsv_path: Any,
                              data_rows: List[List[str]], headers: List[str], role_fields: Dict[str, str],
                              sess_lang: str, eff_trace_id: str, sess_row_provs: Dict[Any, str],
                              occurrence_provs: Dict[Any, str], active_text_prov: Optional[str],
                              active_prov: str, stage_err: Optional[Dict[str, Any]],
                              generation: Optional[int]) -> bool:
        new_fp = _session_fingerprint(storage_adapter, session_zid, data_rows, headers, role_fields)
        if not self._cache_translated_stage(
            arbiter, session_zid, data_rows, new_fp, sess_row_provs, active_text_prov, generation
        ):
            return False
        sorted_rows = sort_session_data_rows(data_rows, headers, sess_lang, self.config, self.resolved_paths, role_fields=role_fields)
        occ_map = occurrence_provs or None
        structured_rows = format_update_rows_dict(sorted_rows, headers, role_fields, row_provenances=sess_row_provs, occurrence_provenances=occ_map)
        with arbiter._lock:
            sess_entry = arbiter.sessions.get(session_zid)
            curr_sents = list(sess_entry["sentences"]) if sess_entry and sess_entry.get("sentences") is not None else None
        event = progressive.translated_stage_event(
            structured_rows, new_fp, sess_row_provs, stage_err,
            provider=active_prov, sentences=curr_sents, text_provenance=active_text_prov,
        )
        safe_write_update_js(
            tsv_path, sorted_rows, headers, role_fields, stage="translated", status=event["status"],
            error=stage_err, zid=session_zid, trace_id=eff_trace_id, text_provenance=active_text_prov,
            row_provenances=sess_row_provs, occurrence_provenances=occ_map, sentences=curr_sents,
            config=self.config, resolved_paths=self.resolved_paths, storage_adapter=storage_adapter,
            emit_controller=False,
        )
        arbiter.emit_event(session_zid, event)
        return True

    def _process_single_lemma_chunk(
        self, arbiter: Any, storage_adapter: Any, session_zid: str, req_zid: str, is_sqlite: bool,
        chunk: List[str], data_rows: List[List[str]], headers: List[str],
        occurrence_keys: Any, col_lemma: int, col_word_dest: int, col_token_order: int,
        sess_lang: str, sess_target: str, tsv_path: Any, comments: Any,
        generation: Optional[int], sess_row_provs: Dict[Any, str],
        occurrence_provs: Dict[Any, str], active_prov: str,
    ) -> Tuple[Optional[Dict[str, Any]], str, bool]:
        self._heartbeat_lemma_worker(storage_adapter, session_zid, is_sqlite)
        chunk_trans, raw_prov, trans_err = self._translate_single_lemma_chunk(
            chunk, sess_lang, sess_target, active_prov, session_zid
        )
        if self._is_progressive_superseded(session_zid, generation):
            return None, active_prov, True
        if trans_err is not None:
            return trans_err, active_prov, False
        chunk_prov, active_prov, superseded = self._update_active_lemma_provider(
            arbiter, session_zid, raw_prov, active_prov, generation
        )
        if superseded:
            return None, active_prov, True
        commit_err, superseded = self._commit_single_lemma_chunk(
            arbiter, storage_adapter, session_zid, req_zid, is_sqlite,
            data_rows, col_lemma, col_word_dest, col_token_order,
            occurrence_keys, chunk_trans, chunk_prov, sess_row_provs,
            occurrence_provs, tsv_path, comments, headers, sess_lang, generation,
        )
        return commit_err, active_prov, superseded

    def _translate_and_persist_lemma_chunks(
        self, arbiter: Any, storage_adapter: Any, session_zid: str, req_zid: str, is_sqlite: bool,
        chunks: List[List[str]], data_rows: List[List[str]], headers: List[str],
        occurrence_keys: Any, col_lemma: int, col_word_dest: int, col_token_order: int,
        sess_lang: str, sess_target: str, tsv_path: Any, comments: Any,
        generation: Optional[int], sess_row_provs: Dict[Any, str],
        occurrence_provs: Dict[Any, str], active_prov: str,
    ) -> Tuple[Optional[Dict[str, Any]], str, bool]:
        for chunk in chunks:
            if self._is_progressive_superseded(session_zid, generation):
                return None, active_prov, True
            chunk_err, active_prov, superseded = self._process_single_lemma_chunk(
                arbiter, storage_adapter, session_zid, req_zid, is_sqlite,
                chunk, data_rows, headers, occurrence_keys, col_lemma, col_word_dest, col_token_order,
                sess_lang, sess_target, tsv_path, comments, generation, sess_row_provs,
                occurrence_provs, active_prov,
            )
            if superseded or chunk_err is not None:
                return chunk_err, active_prov, superseded
        return None, active_prov, False

    @staticmethod
    def _seed_lemma_row_provenances(arbiter: Any, session_zid: str, sess_row_provs: Dict[Any, str]):
        with arbiter._lock:
            existing = dict((arbiter.sessions.get(session_zid) or {}).get("row_provenances", {}) or {})
        for key, value in existing.items():
            sess_row_provs.setdefault(key, value)

    def _emit_lemma_stage_if_active(
        self,
        arbiter: Any,
        storage_adapter: Any,
        session_zid: str,
        is_sqlite: bool,
        tsv_path: Any,
        data_rows: List[List[str]],
        headers: List[str],
        role_fields: Dict[str, str],
        sess_lang: str,
        eff_trace_id: str,
        sess_row_provs: Dict[Any, str],
        occurrence_provs: Dict[Any, str],
        active_text_prov: Optional[str],
        active_prov: str,
        stage_err: Optional[Dict[str, Any]],
        generation: Optional[int],
    ) -> bool:
        if self._wordfill_stage_blocked(storage_adapter, session_zid, is_sqlite, generation):
            return False
        return self._emit_translated_stage(
            arbiter, storage_adapter, session_zid, tsv_path, data_rows, headers,
            role_fields, sess_lang, eff_trace_id, sess_row_provs, occurrence_provs,
            active_text_prov, active_prov, stage_err, generation,
        )

    def _run_lemma_stage(
        self,
        arbiter: Any,
        storage_adapter: Any,
        session_zid: str,
        req_zid: str,
        is_sqlite: bool,
        data_rows: List[List[str]],
        headers: List[str],
        role_fields: Dict[str, str],
        occurrence_keys: Any,
        col_lemma: int,
        col_word_dest: int,
        col_token_order: int,
        sess_lang: str,
        sess_target: str,
        tsv_path: Any,
        comments: Any,
        eff_trace_id: str,
        generation: Optional[int],
        sess_row_provs: Dict[Any, str],
        active_text_prov: Optional[str],
    ) -> Tuple[Optional[Dict[str, Any]], bool]:
        wordfill_updates, existing_wf_provs = self._run_wordfill_stage(
            arbiter, storage_adapter, session_zid, req_zid, is_sqlite,
            data_rows, headers, role_fields, occurrence_keys,
            col_lemma, col_word_dest, sess_lang, tsv_path, comments,
            generation=generation, target_language=sess_target,
        )
        if self._wordfill_stage_blocked(storage_adapter, session_zid, is_sqlite, generation):
            return None, True
        self._seed_lemma_row_provenances(arbiter, session_zid, sess_row_provs)
        lemmas_to_translate = self._collect_untranslated_lemmas(data_rows, col_lemma, col_word_dest)
        lemma_chain, _ = resolve_provider_chain(self.config, task_type='lemma') if self.config else (['google'], 'chain')
        active_prov = lemma_chain[0] if lemma_chain else 'google'
        occurrence_provs: Dict[Any, str] = {}
        progressive.apply_wordfill_provenances(
            wordfill_updates, existing_wf_provs, data_rows, occurrence_keys,
            col_token_order, is_sqlite, sess_row_provs, occurrence_provs,
        )
        stage_err = None
        if lemmas_to_translate:
            chunks = self._build_lemma_chunks(lemmas_to_translate)
            arbiter.emit_event(session_zid, {
                "type": "stage", "stage": "lemma_translation", "status": "in_progress", "provider": active_prov,
            })
            stage_err, active_prov, superseded = self._translate_and_persist_lemma_chunks(
                arbiter, storage_adapter, session_zid, req_zid, is_sqlite,
                chunks, data_rows, headers, occurrence_keys, col_lemma, col_word_dest, col_token_order,
                sess_lang, sess_target, tsv_path, comments, generation, sess_row_provs,
                occurrence_provs, active_prov,
            )
            if superseded:
                return None, True
        if not self._emit_lemma_stage_if_active(
            arbiter, storage_adapter, session_zid, is_sqlite, tsv_path, data_rows, headers,
            role_fields, sess_lang, eff_trace_id, sess_row_provs, occurrence_provs,
            active_text_prov, active_prov, stage_err, generation,
        ):
            return None, True
        return stage_err, False

    def _read_progressive_sqlite_sentences(self, storage_adapter, session_zid):
        try:
            return storage_adapter.db.get_sentences_by_session(session_zid) or [], None
        except Exception as exc:
            err_cls = type(exc).__name__
            logger.error("Authoritative sentence read failed for session %s (%s)", session_zid, err_cls)
            err_dict = progressive.sentence_stage_error(
                RuntimeError(f"Authoritative sentence read failed ({err_cls})"),
                provider='storage',
                code='QUERY_FAILED',
            )
            err_dict['details']['phase'] = 'sentence_read'
            err_dict['details']['error_class'] = err_cls
            return None, err_dict

    def _start_progressive_worker_state(self, storage_adapter, session_zid, is_sqlite):
        if not (is_sqlite and hasattr(storage_adapter, 'db')):
            return None, None
        try:
            now_iso = datetime.now(timezone.utc).isoformat()
            storage_adapter.db.set_worker_status(session_zid, "running", started_at=now_iso)
            storage_adapter.db.update_worker_heartbeat(session_zid, heartbeat_at=now_iso)
            return None, None
        except Exception as exc:
            logger.error(f"Error initializing progressive worker state for session {session_zid}: {exc}\n{traceback.format_exc()}")
            return exc, progressive.startup_persistence_error(exc)

    def _finalize_progressive_execution(self, *, startup_error, **final_state_kwargs):
        finalization_error = None
        try:
            self._publish_progressive_final_state(**final_state_kwargs)
        except Exception as error:
            finalization_error = error
        raise_progressive_finalization_errors(startup_error, finalization_error)

    @staticmethod
    def _build_stage3_dispatch_args(
        is_sqlite: bool,
        session_zid: str,
        occurrence_keys: Any,
        selected_rows: List[int],
    ) -> Tuple[Optional[List[int]], Optional[List[Dict[str, Any]]]]:
        if not is_sqlite:
            return selected_rows, None
        return None, reword.occurrence_target_descriptors(session_zid, occurrence_keys, selected_rows)

    @operation_preferences
    def _execute_progressive_task(
        self,
        session_zid: str,
        arbiter: Any,
        language: str = "en",
        target_lang: str = "ru",
        text_mode: str = "single",
        prompt_name: str = "",
        skip_intellifiller: bool = False,
        zid: Optional[str] = None,
        trace_id: Optional[str] = None,
        generation: Optional[int] = None,
    ):
        req_zid = zid or session_zid
        eff_trace_id = trace_id or f"{req_zid}:progressive:worker"
        storage_adapter = getattr(arbiter, 'storage_adapter', None) or get_storage_adapter(self.config, self.resolved_paths)
        is_sqlite = (getattr(storage_adapter, 'backend_name', '') == 'sqlite')
        results_dir = resolve_results_dir(self.resolved_paths, self.config)
        mapping_path = Path(self.resolved_paths['anki_mapping_file']) if (self.resolved_paths and 'anki_mapping_file' in self.resolved_paths) else None
        mapping = _load_controller_mapping(mapping_path) if mapping_path and mapping_path.exists() else None

        worker_error = None
        startup_error = None
        data_rows = []
        headers = []
        role_fields = {}
        sess_lang = language
        sess_target = target_lang
        tsv_path = None
        active_text_prov = None
        sess_row_provs: Dict[Any, str] = {}

        if self._is_progressive_superseded(session_zid, generation):
            return

        try:
            startup_error, startup_payload = self._start_progressive_worker_state(storage_adapter, session_zid, is_sqlite)
            if startup_error is not None:
                worker_error = progressive.combine_worker_errors(worker_error, startup_payload)
                return
            # 1. Recover / Load session data
            session_data = None
            with arbiter._lock:
                sess = arbiter.sessions.get(session_zid)
                if sess:
                    session_data = {
                        "text": sess.get("text", ""),
                        "comments": list(sess.get("comments", [])),
                        "headers": list(sess.get("headers", [])),
                        "data_rows": [list(r) for r in sess.get("data_rows", [])],
                        "language": sess.get("language") or language,
                        "target_lang": sess.get("target_lang") or target_lang,
                        "text_mode": sess.get("text_mode") or text_mode,
                        "tsv_path": sess.get("tsv_path"),
                    }

            if not session_data:
                t_cand = None if is_sqlite else find_working_tsv(results_dir, session_zid, language, storage_adapter=storage_adapter)
                if t_cand and t_cand.exists():
                    c, h, dr = storage_adapter.load_tsv_rows(t_cand)
                    source_txt = t_cand.with_suffix('.txt')
                    st_text = source_txt.read_text(encoding='utf-8') if source_txt.exists() else ""
                    session_data = {
                        "text": st_text,
                        "comments": c,
                        "headers": h,
                        "data_rows": dr,
                        "language": language,
                        "target_lang": target_lang,
                        "text_mode": text_mode,
                        "tsv_path": str(t_cand),
                    }
                elif is_sqlite:
                    restored = storage_adapter.restore_session(session_zid, results_dir=results_dir)
                    if restored:
                        restored_headers, restored_rows = reword.restored_manifest_rows(restored)
                        session_data = {
                            "text": restored.get("source_text") or restored.get("source_raw_text", ""),
                            "comments": restored.get("comments", []),
                            "headers": restored_headers,
                            "data_rows": restored_rows,
                            "language": restored.get("source_language") or language,
                            "target_lang": restored.get("target_language") or target_lang,
                            "text_mode": text_mode,
                            "tsv_path": restored.get("tsv_path"),
                        }

            if not session_data:
                raise StructuredError(ErrorCode.NOT_FOUND, f"Progressive task could not find session {session_zid}")

            headers = session_data["headers"]
            data_rows = session_data["data_rows"]
            text = session_data["text"]
            sess_lang = session_data["language"] or language
            sess_target = session_data["target_lang"] or target_lang
            role_fields = get_role_fields(mapping, headers) if mapping else {}
            tsv_path = session_zid if is_sqlite else (Path(session_data["tsv_path"]) if session_data.get("tsv_path") else results_dir / f"{session_zid}.{sess_lang}.tsv")

            col_lemma = headers.index(role_fields['lemma']) if 'lemma' in role_fields and role_fields['lemma'] in headers else (headers.index('WordSource') if 'WordSource' in headers else -1)
            col_word_dest = headers.index(role_fields['word_translation']) if 'word_translation' in role_fields and role_fields['word_translation'] in headers else (headers.index('WordDestination') if 'WordDestination' in headers else -1)
            col_sentence_dest = headers.index(role_fields['sentence_destination']) if 'sentence_destination' in role_fields and role_fields['sentence_destination'] in headers else -1
            col_sentence_idx = headers.index(role_fields['sentence_index']) if 'sentence_index' in role_fields and role_fields['sentence_index'] in headers else (headers.index('SentenceSourceIndex') if 'SentenceSourceIndex' in headers else -1)
            col_token_order = headers.index("TokenOrder") if "TokenOrder" in headers else -1
            occurrence_keys = reword.row_keys(
                data_rows, headers, role_fields.get('sentence_index', 'SentenceSourceIndex'),
                min_sentence=0, lemma_field=role_fields.get('lemma'),
            ) if is_sqlite else None

            # Stage 1 pre-read: fail fast on unreadable authoritative SQLite sentences BEFORE
            # emitting source fingerprint or dispatching any translation provider.
            db_sents = []
            if is_sqlite and hasattr(storage_adapter, 'db'):
                db_sents, sentence_read_error = self._read_progressive_sqlite_sentences(
                    storage_adapter, session_zid
                )
                if sentence_read_error is not None:
                    worker_error = progressive.combine_worker_errors(worker_error, sentence_read_error)
                    self._emit_translated_text_stage(
                        arbiter, storage_adapter, session_zid, tsv_path, data_rows, headers, role_fields,
                        sess_lang, eff_trace_id, compute_content_fingerprint(data_rows), "", [],
                        sentence_read_error, None, None,
                    )
                    return

            # Emit initial source stage if not already emitted
            sorted_rows = sort_session_data_rows(data_rows, headers, sess_lang, self.config, self.resolved_paths, role_fields=role_fields)
            safe_write_update_js(tsv_path, sorted_rows, headers, role_fields, stage="source", zid=session_zid, trace_id=eff_trace_id, config=self.config, resolved_paths=self.resolved_paths, storage_adapter=storage_adapter, emit_controller=False)
            arbiter.emit_event(session_zid, {
                "type": "stage",
                "stage": "source",
                "status": "success",
                "rows": format_update_rows_dict(sorted_rows, headers, role_fields),
                "fingerprint": _session_fingerprint(storage_adapter, session_zid, data_rows, headers, role_fields),
            })

            # Stage 1: Text / Sentence Translation
            run_text = self.config.get(SEC_TRIGGERS, 'run_text_translation', fallback='auto') if self.config else 'auto'
            sentence_translated = (
                progressive.sentences_complete(db_sents)
                if db_sents
                else (col_sentence_dest != -1 and any(len(row) > col_sentence_dest and row[col_sentence_dest].strip() for row in data_rows))
            )

            active_text_prov = session_data.get("text_provenance") or session_data.get("textProvenance")
            if not active_text_prov and db_sents:
                active_text_prov = progressive.text_provenance(db_sents, None)

            if not sentence_translated and run_text == 'auto' and text:
                stage1_error, stage1_prov, superseded = self._run_sentence_stage(
                    arbiter, storage_adapter, session_zid, is_sqlite, text, sess_lang, sess_target,
                    text_mode, data_rows, headers, role_fields, col_sentence_idx, col_sentence_dest,
                    tsv_path, session_data["comments"], req_zid, eff_trace_id, generation,
                )
                if superseded:
                    return
                active_text_prov = stage1_prov
                if stage1_error is not None:
                    worker_error = progressive.combine_worker_errors(worker_error, stage1_error)

            # Stage 2: Lemma Base Translation
            stage2_err = None
            run_base = self.config.get(SEC_TRIGGERS, 'run_lemma_base_translation', fallback='auto') if self.config else 'auto'
            if run_base == 'auto' and col_lemma != -1:
                stage2_err, superseded = self._run_lemma_stage(
                    arbiter=arbiter,
                    storage_adapter=storage_adapter,
                    session_zid=session_zid,
                    req_zid=req_zid,
                    is_sqlite=is_sqlite,
                    data_rows=data_rows,
                    headers=headers,
                    role_fields=role_fields,
                    occurrence_keys=occurrence_keys,
                    col_lemma=col_lemma,
                    col_word_dest=col_word_dest,
                    col_token_order=col_token_order,
                    sess_lang=sess_lang,
                    sess_target=sess_target,
                    tsv_path=tsv_path,
                    comments=session_data["comments"],
                    eff_trace_id=eff_trace_id,
                    generation=generation,
                    sess_row_provs=sess_row_provs,
                    active_text_prov=active_text_prov,
                )
                if superseded:
                    return
                if stage2_err is not None:
                    worker_error = progressive.combine_worker_errors(worker_error, stage2_err)

            # Stage 3: Enrichment (IntelliFiller)
            run_enrich = self.config.get(SEC_TRIGGERS, 'run_lemma_enrichment', fallback='manual') if self.config else 'manual'
            enrich_provider = self.config.get(SEC_PIPELINE, 'lemma_reprocess_provider', fallback='intellifiller') if self.config else 'intellifiller'
            if stage2_err is None and not skip_intellifiller and run_enrich == 'auto' and enrich_provider == 'intellifiller':
                selected_rows = []
                col_ipa = progressive.header_index(headers, (role_fields.get('ipa', 'WordSourceIPA'), 'WordSourceIPA'))
                col_morph = progressive.header_index(headers, (role_fields.get('morphology', 'WordSourceMorphologyAI'), 'WordSourceMorphologyAI'))
                for idx, r in enumerate(data_rows):
                    if col_lemma != -1 and len(r) > col_lemma and r[col_lemma].strip():
                        need_dest = col_word_dest == -1 or len(r) <= col_word_dest or not r[col_word_dest].strip()
                        need_ipa = col_ipa != -1 and (len(r) <= col_ipa or not r[col_ipa].strip())
                        need_morph = col_morph != -1 and (len(r) <= col_morph or not r[col_morph].strip())
                        if need_dest or need_ipa or need_morph:
                            selected_rows.append(idx)

                if selected_rows:
                    if self._is_progressive_superseded(session_zid, generation):
                        return
                    dispatch_rows, target_coordinates = self._build_stage3_dispatch_args(
                        is_sqlite, session_zid, occurrence_keys, selected_rows
                    )
                    arbiter.reword_session(
                        session_zid=session_zid,
                        selected_rows=dispatch_rows,
                        target_coordinates=target_coordinates,
                        prompt=prompt_name,
                        language=sess_lang,
                        zid=req_zid,
                        progressive_automatic=True,
                        progressive_generation=generation,
                        progressive_queue=self,
                    )
                    if self._is_progressive_superseded(session_zid, generation):
                        return

        except Exception as e:
            logger.error(f"Error in progressive queue task for session {session_zid}: {e}\n{traceback.format_exc()}")
            worker_error = progressive.combine_worker_errors(
                worker_error,
                {
                    "code": "ERR_PROGRESSIVE_TASK_FAILED",
                    "message": str(e),
                    "provider": "controller",
                    "details": {},
                },
            )
        finally:
            self._finalize_progressive_execution(
                startup_error=startup_error,
                arbiter=arbiter,
                storage_adapter=storage_adapter,
                session_zid=session_zid,
                is_sqlite=is_sqlite,
                tsv_path=tsv_path,
                sess_lang=sess_lang,
                headers=headers,
                data_rows=data_rows,
                role_fields=role_fields,
                mapping=mapping,
                active_text_prov=active_text_prov,
                worker_error=worker_error,
                eff_trace_id=eff_trace_id,
                sess_row_provs=sess_row_provs,
                generation=generation,
            )

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "max_workers": self.max_workers,
                "translation_max_workers": self.translation_max_workers,
                "translation_delay_seconds": self.translation_delay,
                "enrichment_cache_size": len(self._cache),
                "translation_cache_size": len(self._lemma_trans_cache),
                "inflight_enrichments": len(self._inflight_lemmas) + len(self._inflight_progressive_batches),
                "inflight_translations": len(self._inflight_trans),
                "active_progressive_sessions": list(self._active_progressive_sessions.keys()),
            }

    def _collect_task_errors(self, tasks, wait: bool) -> list:
        calls = []
        for task in tasks:
            if not task.cancelled() and (wait or task.done()):
                calls.append(lambda t=task: t.result(timeout=0))
        return run_cleanup(calls)

    def _record_shutdown_errors(self, errors: list):
        with self._lock:
            errors.extend(self._unobserved_progressive_failures)
            self._unobserved_progressive_failures.clear()
            for err in errors:
                if not any(existing is err for existing in self._acknowledged_failures):
                    self._acknowledged_failures.append(err)

    def shutdown(self, wait: bool = True):
        with self._lock:
            self._shutting_down = True
            tasks = set(self._inflight_lemmas.values()) | set(self._inflight_trans.values()) | set(self._active_progressive_sessions.values())
            batch_futures = {entry.future for entry in self._inflight_progressive_batches.values()}
        if not wait:
            for task in tasks | batch_futures:
                task.cancel()
        executors = (self._executor, self._translation_executor, self._progressive_executor)
        errors = run_cleanup([lambda executor=executor: executor.shutdown(wait=wait) for executor in executors])
        errors.extend(self._collect_task_errors(tasks, wait))
        self._record_shutdown_errors(errors)
        if errors:
            raise BaseExceptionGroup('Controller queue disposal failed', list({id(error): error for error in errors}.values()))


def to_one_based_sentence_map(raw, single_unit=False) -> Tuple[Dict[int, str], Dict[int, str]]:
    """Normalize provider identities once, without inventing alignment."""
    from kardenwort_alignment import normalize_sentence_result
    try:
        return normalize_sentence_result(raw, single_unit=single_unit)
    except ValueError as exc:
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, str(exc)) from exc


def pair_sentence_records(records: List[Dict[str, Any]]) -> Tuple[List[str], List[str]]:
    """Build aligned (sources, destinations) lists from sentence records, omitting incomplete pairs."""
    ordered = sorted(records or [], key=lambda s: int(s.get("sentence_index") or 0))
    pairs = [(str(s.get("sentence_source") or "").strip(), str(s.get("sentence_destination") or "").strip()) for s in ordered]
    pairs = [(src, dst) for src, dst in pairs if src and dst]
    srcs = [p[0] for p in pairs]
    dests = [p[1] for p in pairs]
    return srcs, dests


# ---------------------------------------------------------------------------
# In-Memory Session Arbiter & SSE Event Dispatcher
# ---------------------------------------------------------------------------
from kardenwort_events import EventDispatcher, STREAM_CLOSED


_SESSION_DELETED = object()
_SESSION_EVICTED = object()


@dataclass(frozen=True)
class _CachePublishResult:
    headers: List[str]
    rows: List[List[str]]
    fingerprint: str
    row_provenances: Dict[Any, Any]
    deleted: bool = False


# ---------------------------------------------------------------------------
class SessionArbiter:
    """
    Maintains centralized in-memory session states, serializes concurrent mutations,
    and manages Server-Sent Events (SSE) subscriber channels.
    """

    config = OperationConfiguration()

    def __init__(self, config: Any, resolved_paths: Dict[str, Any], wordfill_cfg: Optional[Dict[str, Any]] = None):
        self.config = config
        self.resolved_paths = resolved_paths
        self.wordfill_cfg = wordfill_cfg or resolve_wordfill_config(config, resolved_paths)
        self.sessions: Dict[str, Dict[str, Any]] = {}
        self._session_revisions: Dict[str, int] = {}
        self._session_last_used: Dict[str, float] = {}
        self._active_session_ops: Dict[str, int] = {}
        self._session_io_gates: Dict[str, List[Any]] = {}
        self._save_order_gates: Dict[str, List[Any]] = {}
        self._retext_commit_gates: Dict[str, List[Any]] = {}
        self._retext_admission_seqs: Dict[str, int] = {}
        self._retext_committed_seqs: Dict[str, int] = {}
        self._client_save_seqs: Dict[Tuple[str, str], int] = {}
        self._client_in_flight_saves: Dict[Tuple[str, str], Set[int]] = {}
        self._field_write_chains: Dict[Tuple[str, Any], Tuple[str, int, Set[Any], Any]] = {}
        self._session_cache_max = _positive_int_config(
            config, "server", "session_cache_max", _DEFAULT_SESSION_CACHE_MAX
        )
        self._session_cache_idle_ttl = _positive_float_config(
            config, "server", "session_cache_idle_ttl_seconds", _DEFAULT_SESSION_CACHE_IDLE_TTL_SECONDS
        )
        self._lock = threading.Lock()
        self.enrichment_queue = EnrichmentQueue(config, resolved_paths)
        try:
            register_failover_callback(self._on_global_failover)
        except Exception as reg_err:
            logger.warning("Failed registering global failover callback: %s", reg_err)

    def _bump_session_revision_locked(self, session_zid: str, now: Optional[float] = None) -> int:
        rev = self._session_revisions.get(session_zid, 0) + 1
        self._session_revisions[session_zid] = rev
        if session_zid in self.sessions:
            self._session_last_used[session_zid] = _monotonic_now() if now is None else float(now)
        return rev

    def _evict_session_locked(self, session_zid: str) -> None:
        self.sessions.pop(session_zid, None)
        self._session_last_used.pop(session_zid, None)
        self._session_revisions[session_zid] = self._session_revisions.get(session_zid, 0) + 1

    def evict_session_cache(self, session_zid: str) -> None:
        with self._lock:
            self._evict_session_locked(session_zid)

    def invalidate_deleted_sessions(self, deleted_zids: List[str]) -> None:
        clean_zids = [str(z) for z in (deleted_zids or []) if str(z).strip()]
        if not clean_zids:
            return
        with self.enrichment_queue._lock:
            for z in clean_zids:
                self.enrichment_queue._progressive_generations[z] = (
                    self.enrichment_queue._progressive_generations.get(z, 0) + 1
                )
            self.enrichment_queue._prune_generations_locked()
            with self._lock:
                for z in clean_zids:
                    self._evict_session_locked(z)
                    self._clear_session_save_ordering_locked(z)

    def _is_session_active_locked(self, session_zid: str, active_progressive: set) -> bool:
        if session_zid in active_progressive:
            return True
        if (
            self._active_session_ops.get(session_zid, 0) > 0
            or session_zid in self._session_io_gates
            or session_zid in self._retext_commit_gates
        ):
            return True
        return EventDispatcher.get_instance().has_subscribers(session_zid)

    def prune_idle_caches(self, now: Optional[float] = None) -> None:
        stamp = _monotonic_now() if now is None else float(now)
        self.enrichment_queue.prune_idle_caches(now=stamp)
        with self.enrichment_queue._lock:
            active_prog = set(self.enrichment_queue._active_progressive_sessions.keys())
            with self._lock:
                self._prune_idle_sessions_locked(active_prog, stamp)

    def _prune_idle_sessions_locked(self, active_progressive: set, now: float) -> None:
        idle_entries = []
        for zid in list(self.sessions):
            if self._is_session_active_locked(zid, active_progressive):
                continue
            last_used = self._session_last_used.get(zid, now)
            if (now - last_used) > self._session_cache_idle_ttl:
                self._evict_session_locked(zid)
            else:
                idle_entries.append((last_used, zid))
        excess = len(self.sessions) - self._session_cache_max
        if excess > 0 and idle_entries:
            idle_entries.sort()
            for _, zid in idle_entries[:excess]:
                self._evict_session_locked(zid)
        rev_limit = max(self._session_cache_max * 4, 256)
        pinned = (
            set(self.sessions) | active_progressive | set(self._active_session_ops)
            | set(self._session_io_gates) | set(self._retext_commit_gates)
        )
        if len(self._session_revisions) > rev_limit:
            stale_revs = [z for z in list(self._session_revisions) if z not in pinned]
            for z in stale_revs[:len(self._session_revisions) - rev_limit]:
                self._session_revisions.pop(z, None)
        if len(self._retext_admission_seqs) > rev_limit:
            stale_rt = [z for z in list(self._retext_admission_seqs) if z not in pinned]
            for z in stale_rt[:len(self._retext_admission_seqs) - rev_limit]:
                self._retext_admission_seqs.pop(z, None)
                self._retext_committed_seqs.pop(z, None)
        self._prune_save_ordering_locked(pinned)

    def _clear_session_save_ordering_locked(self, session_zid: str) -> None:
        for key in [k for k in self._client_save_seqs if k[0] == session_zid]:
            self._client_save_seqs.pop(key, None)
        for key in [k for k in self._field_write_chains if k[0] == session_zid]:
            self._field_write_chains.pop(key, None)

    def _prune_save_ordering_locked(self, pinned: Set[str]) -> None:
        seq_limit = max(self._session_cache_max * 8, 512)
        if len(self._client_save_seqs) > seq_limit:
            stale = [k for k in list(self._client_save_seqs) if k[0] not in pinned and k not in self._client_in_flight_saves]
            for k in stale[:len(self._client_save_seqs) - seq_limit]:
                self._client_save_seqs.pop(k, None)
        chain_limit = max(self._session_cache_max * 16, 1024)
        if len(self._field_write_chains) > chain_limit:
            stale_c = [k for k in list(self._field_write_chains) if k[0] not in pinned]
            for k in stale_c[:len(self._field_write_chains) - chain_limit]:
                self._field_write_chains.pop(k, None)

    @contextmanager
    def _save_order_gate(self, session_zid: str):
        with self._lock:
            entry = self._save_order_gates.get(session_zid)
            if entry is None:
                entry = [threading.Lock(), 0]
                self._save_order_gates[session_zid] = entry
            entry[1] += 1
            gate_lock = entry[0]
        gate_lock.acquire()
        try:
            yield
        finally:
            gate_lock.release()
            with self._lock:
                cur = self._save_order_gates.get(session_zid)
                if cur is not None and cur[0] is gate_lock:
                    cur[1] -= 1
                    if cur[1] <= 0:
                        del self._save_order_gates[session_zid]

    @contextmanager
    def _track_client_save_in_flight(
        self,
        session_zid: str,
        client_id: Optional[str],
        client_save_seq: Optional[int],
    ):
        if client_id is None or client_save_seq is None:
            yield
            return
        key = (session_zid, client_id)
        with self._lock:
            self._client_in_flight_saves.setdefault(key, set()).add(client_save_seq)
        try:
            yield
        finally:
            with self._lock:
                active = self._client_in_flight_saves.get(key)
                if active is not None:
                    active.discard(client_save_seq)
                    if not active:
                        self._client_in_flight_saves.pop(key, None)

    def get_client_save_ordering_status(self, session_zid: str, client_id: str) -> Tuple[int, List[int]]:
        key = (session_zid, client_id)
        with self._lock:
            last_seq = self._client_save_seqs.get(key, 0)
            in_flight = sorted(self._client_in_flight_saves.get(key, ()))
        return last_seq, in_flight

    def _check_client_save_seq_admissible(
        self,
        session_zid: str,
        client_id: Optional[str],
        client_save_seq: Optional[int],
    ) -> None:
        if client_id is None or client_save_seq is None:
            return
        with self._lock:
            last_seq = self._client_save_seqs.get((session_zid, client_id), 0)
        if client_save_seq <= last_seq:
            raise StructuredError(ErrorCode.ROW_STALE, "Superseded save request from this view.")

    def _snapshot_client_field_chains(
        self,
        session_zid: str,
        client_id: Optional[str],
        client_save_seq: Optional[int],
    ) -> Optional[Dict[Any, Tuple[Any, Any]]]:
        if client_id is None or client_save_seq is None:
            return None
        with self._lock:
            return {
                field_key: (frozenset(bases), cur_val)
                for (s_zid, field_key), (owner_cid, last_seq, bases, cur_val) in self._field_write_chains.items()
                if s_zid == session_zid and owner_cid == client_id and last_seq < client_save_seq
            }

    def _record_committed_save_ordering(
        self,
        session_zid: str,
        client_id: Optional[str],
        client_save_seq: Optional[int],
        applied_writes: Sequence[Tuple[Any, ...]],
    ) -> None:
        with self._lock:
            if client_id is not None and client_save_seq is not None:
                key = (session_zid, client_id)
                if client_save_seq > self._client_save_seqs.get(key, 0):
                    self._client_save_seqs[key] = client_save_seq
            for entry in applied_writes:
                tag = entry[0]
                if tag == "invalidate_all":
                    for fk in [k for k in self._field_write_chains if k[0] == session_zid]:
                        self._field_write_chains.pop(fk, None)
                elif tag == "invalidate":
                    inv_ids = set(entry[1])
                    for fk in [
                        k for k in self._field_write_chains
                        if k[0] == session_zid and isinstance(k[1], tuple) and k[1][0] in inv_ids
                    ]:
                        self._field_write_chains.pop(fk, None)
                elif tag == "field":
                    _, field_key, pre_val, new_val = entry
                    full_key = (session_zid, field_key)
                    if client_id is not None and client_save_seq is not None:
                        existing = self._field_write_chains.get(full_key)
                        if (
                            existing is not None
                            and existing[0] == client_id
                            and existing[1] < client_save_seq
                            and existing[3] == pre_val
                        ):
                            self._field_write_chains[full_key] = (
                                client_id, client_save_seq, set(existing[2]) | {pre_val}, new_val
                            )
                        else:
                            self._field_write_chains[full_key] = (
                                client_id, client_save_seq, {pre_val}, new_val
                            )
                    else:
                        self._field_write_chains.pop(full_key, None)

    @contextmanager
    def _session_io_gate(self, session_zid: str):
        with self._lock:
            entry = self._session_io_gates.get(session_zid)
            if entry is None:
                entry = [threading.Lock(), 0]
                self._session_io_gates[session_zid] = entry
            entry[1] += 1
            gate_lock = entry[0]
        gate_lock.acquire()
        try:
            yield
        finally:
            gate_lock.release()
            with self._lock:
                cur = self._session_io_gates.get(session_zid)
                if cur is not None and cur[0] is gate_lock:
                    cur[1] -= 1
                    if cur[1] <= 0:
                        del self._session_io_gates[session_zid]

    @contextmanager
    def _active_session_op(self, session_zid: str):
        with self._lock:
            self._active_session_ops[session_zid] = self._active_session_ops.get(session_zid, 0) + 1
        try:
            yield
        finally:
            with self._lock:
                rem = self._active_session_ops.get(session_zid, 1) - 1
                if rem <= 0:
                    self._active_session_ops.pop(session_zid, None)
                else:
                    self._active_session_ops[session_zid] = rem

    def _on_global_failover(self, task: str, from_p: str, to_p: str, zid: Optional[str] = None):
        if zid:
            self.notify_provider_failover(zid, task, from_p, to_p)

    def notify_provider_failover(self, session_zid: str, task: str, from_provider: str, to_provider: str):
        from_p = (from_provider or "").strip().lower()
        to_p = (to_provider or "").strip().lower()
        with self._lock:
            sess = self.sessions.get(session_zid)
            if sess is not None:
                if task == 'text':
                    sess['active_text_provider'] = to_p
                elif task == 'lemma':
                    sess['active_lemma_provider'] = to_p
                sess['active_provider'] = to_p

        event = {
            "type": "provider_failover",
            "task": task,
            "from": from_p,
            "to": to_p,
            "provider": to_p,
            "active_provider": to_p,
        }
        if task == 'text':
            event['active_text_provider'] = to_p
        elif task == 'lemma':
            event['active_lemma_provider'] = to_p
        self.emit_event(session_zid, event)

    @property
    def subscribers(self) -> Dict[str, List[queue.Queue]]:
        return EventDispatcher.get_instance()._subscribers

    def register_subscriber(self, session_zid: str) -> queue.Queue:
        return EventDispatcher.get_instance().register(session_zid)

    def unregister_subscriber(self, session_zid: str, q: queue.Queue):
        EventDispatcher.get_instance().unregister(session_zid, q)

    def emit_event(self, session_zid: str, event_data: Dict[str, Any]):
        EventDispatcher.get_instance().publish(session_zid, event_data)

    _publish_event = emit_event

    @operation_preferences
    def create_session(
        self,
        text: str,
        language: str,
        target_lang: Optional[str] = None,
        text_mode: str = "single",
        sections: Optional[str] = None,
        theme: Optional[str] = None,
        zid: Optional[str] = None,
        bypass_lang_check: bool = False,
    ) -> Dict[str, Any]:
        language, target_lang, valid_zid = _validate_create_session_identity(language, target_lang, zid)
        req_zid = valid_zid or generate_unique_zid()
        target_lang = target_lang or self.config.get(SEC_SETTINGS, 'default_target_language', fallback='ru')

        # Run core lookup flow
        res = core_lookup(
            text=text,
            language=language,
            target_lang=target_lang,
            fmt="html",
            text_mode=text_mode,
            sections=sections,
            theme=theme,
            zid=req_zid,
            wordfill_cfg=self.wordfill_cfg,
            config=self.config,
            resolved_paths=self.resolved_paths,
            goldendict=getattr(self, 'goldendict', {}),
            bypass_lang_check=bypass_lang_check
        )

        session_zid = res["session_zid"]

        init_row_provenances = {}
        headers = res.get("headers", [])
        data_rows = res.get("data_rows", [])
        mapping = load_anki_mapping(self.resolved_paths.get('anki_mapping_file')) if (self.resolved_paths and 'anki_mapping_file' in self.resolved_paths) else None
        role_fields = get_role_fields(mapping, headers) if mapping else {}
        col_word_dest = headers.index(role_fields['word_translation']) if 'word_translation' in role_fields and role_fields['word_translation'] in headers else -1
        col_token_order = headers.index("TokenOrder") if "TokenOrder" in headers else -1

        is_sqlite = (self.resolved_paths.get('storage_backend') == 'sqlite') if self.resolved_paths else False
        storage_adapter = get_storage_adapter(self.config, self.resolved_paths) if is_sqlite else None

        stored_provs = res.get("row_provenances") or res.get("rowProvenances") or {}
        if not stored_provs and is_sqlite:
            try:
                db_words = storage_adapter.db.get_words_by_session(session_zid)
                for w in db_words:
                    w_prov = w.get("word_provenance")
                    if w_prov:
                        t_ord = str(w.get("token_order", ""))
                        if t_ord:
                            stored_provs[t_ord] = w_prov
                            if t_ord.isdigit():
                                stored_provs[int(t_ord)] = w_prov
            except sqlite3.Error as exc:
                logger.warning(
                    "Failed loading stored word provenances from SQLite for session %s: %s",
                    session_zid,
                    exc,
                )

        if stored_provs:
            init_row_provenances.update(stored_provs)

        init_text_prov = res.get("text_provenance") or res.get("textProvenance")
        if not init_text_prov and is_sqlite:
            try:
                db_sents = storage_adapter.db.get_sentences_by_session(session_zid)
                if db_sents:
                    init_text_prov = next((s.get("text_provenance") for s in db_sents if s.get("text_provenance")), None)
            except sqlite3.Error as exc:
                logger.warning(
                    "Failed loading stored text provenance from SQLite for session %s: %s",
                    session_zid,
                    exc,
                )
        text_chain, text_strat = resolve_provider_chain(self.config, task_type='text') if self.config else (['google'], 'chain')
        main_text_provider = text_chain[0] if text_chain else 'google'
        lemma_chain, lemma_strat = resolve_provider_chain(self.config, task_type='lemma') if self.config else (['google'], 'chain')
        main_lemma_provider = lemma_chain[0] if lemma_chain else 'google'

        check_ips_str = self.config.get(SEC_PIPELINE, 'fast_connectivity_check_ips', fallback=self.config.get(SEC_PIPELINE, 'fast_connectivity_check_ip', fallback='8.8.8.8, 1.1.1.1')) if self.config and self.config.has_section(SEC_PIPELINE) else ''
        check_ips = [ip.strip() for ip in check_ips_str.split(',') if ip.strip()]

        active_text_p = main_text_provider
        active_lemma_p = main_lemma_provider
        need_text_offline_probe = lemma_routing.should_probe_offline_fallback(
            text_strat, active_text_p, OFFLINE_TRANSLATION_PROVIDERS
        )
        need_lemma_offline_probe = lemma_routing.should_probe_offline_fallback(
            lemma_strat, active_lemma_p, OFFLINE_TRANSLATION_PROVIDERS
        )
        if check_ips and (need_text_offline_probe or need_lemma_offline_probe):
            if not is_network_online_multi(hosts=check_ips):
                if need_text_offline_probe:
                    active_text_p = 'argos'
                    record_provider_failover(main_text_provider, config=self.config, resolved_paths=self.resolved_paths, task_type='text')
                if need_lemma_offline_probe:
                    active_lemma_p = 'argos'
                    record_provider_failover(main_lemma_provider, config=self.config, resolved_paths=self.resolved_paths, task_type='lemma')
                record_session_active_provider(session_zid, text=active_text_p, lemma=active_lemma_p, provider=active_lemma_p or active_text_p, config=self.config, resolved_paths=self.resolved_paths)

        if text_strat != 'strict' and is_provider_cooled_down(active_text_p, config=self.config, resolved_paths=self.resolved_paths, task_type='text'):
            for cand in text_chain:
                if not is_provider_cooled_down(cand, config=self.config, resolved_paths=self.resolved_paths, task_type='text'):
                    active_text_p = cand
                    break

        if lemma_strat != 'strict' and is_provider_cooled_down(active_lemma_p, config=self.config, resolved_paths=self.resolved_paths, task_type='lemma'):
            for cand in lemma_chain:
                if not is_provider_cooled_down(cand, config=self.config, resolved_paths=self.resolved_paths, task_type='lemma'):
                    active_lemma_p = cand
                    break

        if active_text_p != main_text_provider or active_lemma_p != main_lemma_provider:
            record_session_active_provider(session_zid, text=active_text_p, lemma=active_lemma_p, provider=active_lemma_p or active_text_p, config=self.config, resolved_paths=self.resolved_paths)

        if not init_text_prov and res.get("sentence_translation"):
            init_text_prov = f"live:{active_text_p}"

        with self._lock:
            self.sessions[session_zid] = {
                "session_zid": session_zid,
                "language": language,
                "target_lang": target_lang,
                "text": text,
                "tsv_path": res["tsv_path"],
                "comments": res["comments"],
                "headers": res["headers"],
                "data_rows": res["data_rows"],
                "role_fields": dict(role_fields),
                "sentence_translation": res["sentence_translation"],
                "active_text_provider": active_text_p,
                "active_lemma_provider": active_lemma_p,
                "active_provider": active_lemma_p or active_text_p,
                "text_provenance": init_text_prov,
                "textProvenance": init_text_prov,
                "row_provenances": init_row_provenances,
                "fingerprint": res["fingerprint"],
                "lock": threading.Lock(),
                "created_at": time.time(),
            }
            self._bump_session_revision_locked(session_zid)
        self.prune_idle_caches()

        res["active_text_provider"] = active_text_p
        res["active_lemma_provider"] = active_lemma_p
        res["active_provider"] = active_lemma_p or active_text_p
        res["row_provenances"] = init_row_provenances
        res["rowProvenances"] = init_row_provenances
        if init_text_prov:
            res["text_provenance"] = init_text_prov
            res["textProvenance"] = init_text_prov

        # Emit initial source stage event
        self.emit_event(session_zid, {
            "type": "stage",
            "stage": "source",
            "status": "success",
            "active_text_provider": active_text_p,
            "active_lemma_provider": active_lemma_p,
            "active_provider": active_lemma_p or active_text_p,
            "rows": res["data_rows"],
            "row_provenances": init_row_provenances,
            "rowProvenances": init_row_provenances,
            "fingerprint": res["fingerprint"]
        })

        if "html" in res:
            res["html_b64"] = encode(res["html"])

        return res

    start_session = create_session

    def _capture_save_pre_state(self, session_zid: str):
        with self.enrichment_queue._lock:
            pre_gen = self.enrichment_queue._progressive_generations.get(session_zid, 0)
            with self._lock:
                session = self.sessions.get(session_zid)
                pre_id = id(session) if session is not None else None
                pre_rev = self._session_revisions.get(session_zid, 0)
                memo_lang = session.get("language") if session else None
                memo_path = session.get("tsv_path") if session else None
        return pre_gen, pre_id, pre_rev, memo_lang, memo_path

    def _resolve_save_snapshot_rows(self, adapter, session_zid, res, committed_snapshot, memo_path):
        if adapter.backend_name == "sqlite":
            return reword.restored_manifest_rows(adapter.restore_session(session_zid))
        if committed_snapshot.get("headers") is not None and committed_snapshot.get("data_rows") is not None:
            return committed_snapshot["headers"], committed_snapshot["data_rows"]
        stored_path = memo_path or res.get("tsv_path")
        if stored_path and Path(stored_path).is_file():
            _, headers, rows = adapter.load_tsv_rows(stored_path)
            return headers, rows
        return None, None

    def _apply_save_cache_if_current(self, session_zid, pre_gen, pre_id, pre_rev, fingerprint, headers, rows) -> Optional[int]:
        with self.enrichment_queue._lock:
            if self.enrichment_queue._progressive_generations.get(session_zid, 0) != pre_gen:
                return None
            with self._lock:
                current = self.sessions.get(session_zid)
                if current is None or id(current) != pre_id:
                    return None
                cur_rev = self._session_revisions.get(session_zid, 0)
                if cur_rev != pre_rev:
                    return cur_rev
                current["fingerprint"] = fingerprint
                if headers is not None and rows is not None:
                    current["headers"] = headers
                    current["data_rows"] = rows
                self._bump_session_revision_locked(session_zid)
                return None

    def _reconcile_raced_sqlite_cache(self, adapter, session_zid, pre_gen, pre_id, observed_rev) -> None:
        try:
            restored = adapter.restore_session(session_zid)
        except StructuredError as exc:
            if exc.error_code == ErrorCode.NOT_FOUND:
                self.evict_session_cache(session_zid)
            return
        headers, rows = reword.restored_manifest_rows(restored)
        headers = list(headers)
        rows = [list(r) for r in rows]
        fp = canonical_sqlite_fingerprint(restored)
        self._apply_save_cache_if_current(session_zid, pre_gen, pre_id, observed_rev, fp, headers, rows)

    def _reconcile_raced_tsv_cache(self, adapter, session_zid, pre_gen, pre_id, observed_rev, tsv_path) -> None:
        with self._session_io_gate(session_zid):
            reloaded = self._reload_tsv_session_rows(adapter, session_zid, tsv_path, {})
        if reloaded is None:
            return
        headers, rows, fp, _ = reloaded
        self._apply_save_cache_if_current(session_zid, pre_gen, pre_id, observed_rev, fp, headers, rows)

    def _publish_save_snapshot(self, adapter, session_zid, res, committed_snapshot, pre_gen, pre_id, pre_rev, memo_path) -> None:
        if pre_id is None:
            return
        headers, rows = self._resolve_save_snapshot_rows(adapter, session_zid, res, committed_snapshot, memo_path)
        raced_rev = self._apply_save_cache_if_current(
            session_zid, pre_gen, pre_id, pre_rev, res["fingerprint"], headers, rows,
        )
        if raced_rev is None:
            return
        if adapter.backend_name == "sqlite":
            self._reconcile_raced_sqlite_cache(adapter, session_zid, pre_gen, pre_id, raced_rev)
        else:
            self._reconcile_raced_tsv_cache(adapter, session_zid, pre_gen, pre_id, raced_rev, memo_path or res.get("tsv_path"))

    def save_session(
        self,
        session_zid: str,
        deltas: List[Dict[str, Any]],
        fingerprint: Optional[str] = None,
        language: Optional[str] = None,
        zid: Optional[str] = None,
        receipt: Optional[SaveReceipt] = None,
        client_id: Optional[str] = None,
        client_save_seq: Optional[int] = None,
    ) -> Dict[str, Any]:
        session_zid = _validate_http_session_zid(session_zid, field_name="session_zid")
        req_zid = _validate_optional_http_zid(zid) or generate_unique_zid()
        validated_lang = _validate_optional_http_language(language)
        try:
            bundle_contracts.validate_save_deltas_batch(deltas)
            norm_client_id, norm_client_seq = bundle_contracts.parse_optional_client_save_ordering(
                client_id, client_save_seq
            )
        except bundle_contracts.BundleContractError as exc:
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, str(exc)) from exc
        adapter = getattr(self, 'storage_adapter', None) or get_storage_adapter(self.config, self.resolved_paths)
        is_sqlite = (getattr(adapter, 'backend_name', '') == 'sqlite')
        if is_sqlite and receipt is not None and receipt.session != session_zid:
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, 'Save receipt session mismatch')

        with self._active_session_op(session_zid), self._track_client_save_in_flight(
            session_zid, norm_client_id, norm_client_seq
        ):
            with self._save_order_gate(session_zid):
                pre_gen, pre_id, pre_rev, memo_lang, memo_path = self._capture_save_pre_state(session_zid)
                committed_snapshot: Dict[str, Any] = {}
                applied_writes: List[Tuple[Any, ...]] = []
                field_chains = self._snapshot_client_field_chains(session_zid, norm_client_id, norm_client_seq)
                save_kwargs = dict(
                    tsv_path_or_session=session_zid,
                    deltas=deltas,
                    config=self.config,
                    resolved_paths=self.resolved_paths,
                    fingerprint=fingerprint,
                    zid=req_zid,
                    language=validated_lang or _validate_optional_http_language(memo_lang),
                    snapshot_out=committed_snapshot if (pre_id is not None and is_sqlite) else None,
                    explicit_session_key=True,
                    field_write_chains=field_chains,
                    applied_writes_out=applied_writes,
                    pre_plan_check=lambda: self._check_client_save_seq_admissible(
                        session_zid, norm_client_id, norm_client_seq
                    ),
                )
                if receipt is not None:
                    if not is_sqlite:
                        raise StructuredError(ErrorCode.INVALID_PAYLOAD, 'Save recovery requires SQLite')
                    save_kwargs['receipt'] = receipt
                if is_sqlite:
                    res = core_edit_save(**save_kwargs)
                else:
                    with self._session_io_gate(session_zid):
                        res = core_edit_save(**save_kwargs)

                if res.pop('_receipt_duplicate', False) or res.get('status') == 'uncommitted':
                    return res
                if is_sqlite and res.get('session_zid') != session_zid:
                    raise StructuredError(ErrorCode.INVALID_STATE, 'Save acknowledgement session mismatch')
                self._record_committed_save_ordering(
                    session_zid, norm_client_id, norm_client_seq, applied_writes
                )
            self._publish_save_snapshot(
                adapter, session_zid, res, committed_snapshot, pre_gen, pre_id, pre_rev, memo_path,
            )

        raw_selection = res.get("shared_selection")
        selection = copy.deepcopy(raw_selection) if isinstance(raw_selection, dict) else None
        # Broadcast state mutation event to all connected SSE clients only after commit
        with committed_delivery(session_zid, res['fingerprint']):
            self.emit_event(session_zid, {
                "type": "update",
                "stage": "saved",
                "status": "success",
                "session_zid": session_zid,
                "fingerprint": res["fingerprint"],
                "deltas": deltas,
                "shared_selection": selection,
                "zid": res["zid"]
            })

        return res

    def resolve_save_receipt(self, receipt: SaveReceipt):
        adapter = getattr(self, 'storage_adapter', None) or get_storage_adapter(self.config, self.resolved_paths)
        if adapter.backend_name != 'sqlite':
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, 'Save recovery requires SQLite')
        with adapter.db.transaction() as conn:
            if not conn.execute(
                'SELECT 1 FROM sessions WHERE zid = ? AND deleted_at IS NULL', (receipt.session,)
            ).fetchone():
                raise StructuredError(ErrorCode.NOT_FOUND, 'SQLite edit session not found')
            return receipt.resolve(conn)

    def _retext_memo(self, session_zid):
        with self._lock:
            return dict(self.sessions.get(session_zid, {}))

    def _retext_path(self, adapter, session_zid, memo, path=None):
        if adapter.backend_name == 'sqlite':
            return session_zid
        candidate = path or memo.get('tsv_path')
        if candidate:
            return Path(candidate)
        language = (
            _validate_optional_http_language(memo.get('language'))
            or self.config.get(SEC_SETTINGS, 'default_language', fallback='en')
        )
        results = resolve_results_dir(self.resolved_paths, self.config)
        return (
            find_working_tsv(results, session_zid, language, storage_adapter=adapter, allow_direct_path=False)
            or results / f'{session_zid}.{language}.tsv'
        )

    @staticmethod
    def _prepare_legacy_retext(adapter, path, memo):
        if adapter.backend_name == 'sqlite' or path.exists():
            return
        if memo.get('headers') and memo.get('data_rows'):
            path.parent.mkdir(parents=True, exist_ok=True)
            save_tsv_rows_safely(path, memo.get('comments', []), memo['headers'], memo['data_rows'])

    @staticmethod
    def _retext_maps(sentence_trans, sentence_map, padded_map):
        from kardenwort_alignment import persistence_map
        try:
            main = persistence_map(sentence_trans if sentence_map is None else sentence_map)
            padded = persistence_map(padded_map if padded_map is not None else sentence_trans.get('PADDED', {}))
            if not main:
                raise ValueError('Retext persistence requires a non-empty one-based sentence map')
            return main, padded
        except (ValueError, AttributeError) as exc:
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, str(exc)) from exc

    def _tsv_or_noop_gate(self, adapter, session_zid: str):
        return nullcontext() if getattr(adapter, 'backend_name', '') == 'sqlite' else self._session_io_gate(session_zid)

    def _current_session_revision(self, session_zid: str) -> int:
        with self._lock:
            return self._session_revisions.get(session_zid, 0)

    @staticmethod
    def _refresh_sqlite_restored_rows(adapter, session_zid, headers, rows):
        fresh = _restore_sqlite_session_for_fingerprint(adapter, session_zid)
        if not _is_restored_rows_dict(fresh):
            return headers, rows, None
        fresh_headers, fresh_rows = reword.restored_manifest_rows(fresh)
        return list(fresh_headers), [list(r) for r in fresh_rows], fresh

    @contextmanager
    def _retext_commit_gate(self, session_zid: str):
        with self._lock:
            entry = self._retext_commit_gates.get(session_zid)
            if entry is None:
                entry = [threading.Lock(), 0]
                self._retext_commit_gates[session_zid] = entry
            entry[1] += 1
            gate_lock = entry[0]
        gate_lock.acquire()
        try:
            yield
        finally:
            gate_lock.release()
            with self._lock:
                cur = self._retext_commit_gates.get(session_zid)
                if cur is not None and cur[0] is gate_lock:
                    cur[1] -= 1
                    if cur[1] <= 0:
                        del self._retext_commit_gates[session_zid]

    def get_retext_seq(self, session_zid: str) -> int:
        with self._lock:
            return int(self._retext_committed_seqs.get(session_zid, 0))

    def _admit_retext_request(self, session_zid: str) -> int:
        with self.enrichment_queue._lock:
            self.enrichment_queue._progressive_generations[session_zid] = (
                self.enrichment_queue._progressive_generations.get(session_zid, 0) + 1
            )
            self.enrichment_queue._prune_generations_locked()
            with self._lock:
                seq = self._retext_admission_seqs.get(session_zid, 0) + 1
                self._retext_admission_seqs[session_zid] = seq
                return seq

    def _is_retext_superseded(self, session_zid: str, admitted_seq: int) -> bool:
        with self._lock:
            return self._retext_admission_seqs.get(session_zid, 0) != admitted_seq

    def _record_committed_retext_seq(self, session_zid: str, admitted_seq: int) -> None:
        with self._lock:
            if admitted_seq > self._retext_committed_seqs.get(session_zid, 0):
                self._retext_committed_seqs[session_zid] = admitted_seq

    def _retext_superseded_payload(
        self, session_zid: str, admitted_seq: int, request_id: Optional[str],
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            'status': 'skipped',
            'reason': 'superseded',
            'message': 'Re-text superseded by a newer admitted request',
            'session_zid': session_zid,
            'retext_seq': self.get_retext_seq(session_zid),
            'admitted_retext_seq': admitted_seq,
        }
        if request_id is not None:
            payload['retext_request_id'] = request_id
        return payload

    def _load_retext_rows_checked(self, adapter, path, session_zid):
        try:
            return adapter.load_tsv_rows(path)
        except StructuredError as exc:
            if adapter.backend_name == 'sqlite' and exc.error_code in (ErrorCode.NOT_FOUND, ErrorCode.ROW_STALE):
                self.evict_session_cache(session_zid)
                raise StructuredError(ErrorCode.NOT_FOUND, f"Session '{session_zid}' was deleted or trashed") from exc
            raise

    def _persist_retext_sqlite_checked(self, adapter, session_zid, main, padded, provenance, req_zid, headers, rows):
        try:
            adapter.persist_retext(session_zid, main, padded, provenance=provenance, zid=req_zid)
        except StructuredError as exc:
            if exc.error_code in (ErrorCode.NOT_FOUND, ErrorCode.ROW_STALE):
                self.evict_session_cache(session_zid)
                raise StructuredError(ErrorCode.NOT_FOUND, f"Session '{session_zid}' was deleted or trashed") from exc
            raise
        fresh_headers, fresh_rows, _ = self._refresh_sqlite_restored_rows(adapter, session_zid, headers, rows)
        return fresh_headers, fresh_rows

    def _persist_retext_rows(self, adapter, path, session_zid, memo, main, padded, provenance, req_zid):
        from kardenwort_alignment import patch_translation_rows
        with self._tsv_or_noop_gate(adapter, session_zid), adapter.file_lock(path):
            comments, headers, rows = self._load_retext_rows_checked(adapter, path, session_zid)
            roles = memo.get('role_fields') or get_role_fields(_load_controller_mapping(self.resolved_paths['anki_mapping_file']), headers)
            try:
                rows = patch_translation_rows(rows, headers, roles, main, padded)
            except ValueError as exc:
                raise StructuredError(ErrorCode.INVALID_STATE, str(exc)) from exc
            if adapter.backend_name == 'sqlite':
                headers, rows = self._persist_retext_sqlite_checked(
                    adapter, session_zid, main, padded, provenance, req_zid, headers, rows
                )
            else:
                adapter.save_tsv_rows_safely(path, comments, headers, rows)
        return comments, headers, rows, roles

    @staticmethod
    def _retext_fingerprint(adapter, session_zid, rows):
        return _session_fingerprint(adapter, session_zid, rows)

    def _persist_retext_updates(self, session_zid, sentence_trans, active_text_prov=None,
                                req_zid=None, tsv_path=None, active_text_provider=None,
                                translated_text=None, sentence_map=None, padded_map=None):
        main, padded = self._retext_maps(sentence_trans, sentence_map, padded_map)
        adapter = getattr(self, 'storage_adapter', None) or get_storage_adapter(self.config, self.resolved_paths)
        memo = self._retext_memo(session_zid)
        path = self._retext_path(adapter, session_zid, memo, tsv_path)
        self._prepare_legacy_retext(adapter, path, memo)
        provenance = active_text_prov or getattr(sentence_trans, 'provenance', 'live:retext')
        provider = active_text_provider or str(provenance).removeprefix('live:')
        if translated_text is None:
            translated_text = format_translated_html(sentence_trans, text_mode=memo.get('text_mode', 'single'), text=memo.get('text', ''), config=self.config)
        base_rev = self._current_session_revision(session_zid)
        comments, headers, rows, roles = self._persist_retext_rows(adapter, path, session_zid, memo, main, padded, provenance, req_zid)
        result = dict(status='success', session_zid=session_zid, comments=comments, headers=headers,
                      data_rows=rows, role_fields=roles, fingerprint=self._retext_fingerprint(adapter, session_zid, rows),
                      tsv_path=path, translated_text=translated_text, translatedText=translated_text,
                      text_provenance=provenance, textProvenance=provenance, active_text_provider=provider)
        self._cache_retext_result(session_zid, result, sentence_trans, adapter=adapter, base_rev=base_rev)
        return result

    @staticmethod
    def _retext_extra_fields(result, raw) -> Dict[str, Any]:
        return {
            'translated_text': result['translated_text'],
            'translatedText': result['translatedText'],
            'text_provenance': result['text_provenance'],
            'textProvenance': result['textProvenance'],
            'active_text_provider': result['active_text_provider'],
            'active_provider': result['active_text_provider'],
            'sentence_translation': raw,
        }

    def _retext_cache_inputs(self, session_zid, result, adapter, base_rev):
        eff_adapter = adapter or getattr(self, 'storage_adapter', None) or get_storage_adapter(self.config, self.resolved_paths)
        rev = self._current_session_revision(session_zid) if base_rev is None else base_rev
        tsv_path = None if getattr(eff_adapter, 'backend_name', '') == 'sqlite' else result.get('tsv_path')
        return eff_adapter, rev, tsv_path

    def _cache_retext_result(self, session_zid, result, raw, *, adapter=None, base_rev=None):
        eff_adapter, rev, tsv_path = self._retext_cache_inputs(session_zid, result, adapter, base_rev)
        pub = self._publish_revision_guarded_cache(
            eff_adapter, session_zid, rev,
            result.get('headers') or [], result['data_rows'], result['fingerprint'],
            result.get('role_fields') or {}, tsv_path=tsv_path,
            extra_fields=self._retext_extra_fields(result, raw), pop_keys=('sentences',),
        )
        result['headers'], result['data_rows'], result['fingerprint'] = pub.headers, pub.rows, pub.fingerprint

    @staticmethod
    def _read_retext_sentences(adapter, session_zid):
        if adapter.backend_name != 'sqlite':
            return []
        from kardenwort_alignment import validate_authoritative_records
        try:
            records = adapter.db.get_sentences_by_session(session_zid)
            validate_authoritative_records(records)
            return records
        except Exception as exc:
            raise StructuredError(ErrorCode.DESK_FAILED, f'Re-text sentence read failed for session {session_zid}') from exc

    def _read_retext_source(self, adapter, session_zid, memo, path, records):
        from kardenwort_alignment import sentence_sources
        if records:
            return sentence_sources(records)
        if adapter.backend_name != 'sqlite':
            source = Path(path).with_suffix('.txt')
            if source.exists():
                return source.read_text(encoding='utf-8')
        if memo.get('text'):
            return memo['text']
        try:
            recovered = adapter.restore_session(session_zid).get('source_text', '')
        except Exception as exc:
            raise StructuredError(ErrorCode.DESK_FAILED, 'Re-text source read failed') from exc
        if not recovered:
            raise StructuredError(ErrorCode.DESK_FAILED, f'Source text not recoverable for session {session_zid}')
        return recovered

    def _retext_providers(self):
        providers, strategy = resolve_provider_chain(self.config, task_type='text')
        preferred = self.config.get(SEC_PIPELINE, 'text_reprocess_provider', fallback='').strip().lower()
        ordered = ([preferred] + [p for p in providers if p != preferred]) if preferred else list(providers)
        if not ordered:
            return ['google']
        if strategy in ('strict', 'offline_fallback'):
            return ordered[:1]
        return ordered

    def _translate_retext(self, text, language, target, mode, req_zid):
        last_error = None
        for provider in self._retext_providers():
            try:
                translated = translate_source_text(text, language, target, mode, self.config, self.resolved_paths, provider, zid=req_zid)
                if is_valid_source_translation_output(translated):
                    return translated, provider
                last_error = ValueError(f"Retext provider '{provider}' returned empty or error-sentinel output")
            except Exception as exc:
                logger.warning("Retext provider '%s' failed", provider)
                last_error = exc
        raise StructuredError(ErrorCode.DESK_FAILED, 'All retext providers failed or returned empty output') from last_error

    @staticmethod
    def _align_retext(raw, records):
        from kardenwort_alignment import validate_complete_alignment
        main, padded = to_one_based_sentence_map(raw, single_unit=len(records) == 1)
        if records:
            try:
                validate_complete_alignment(main, records)
            except ValueError as exc:
                raise StructuredError(ErrorCode.INVALID_PAYLOAD, str(exc)) from exc
        return main, padded

    def _commit_and_publish_admitted_retext(
        self, adapter, session_zid, admitted_seq, raw, main, padded, provenance,
        req_zid, path, provider, translated, language, request_id,
    ):
        with self._retext_commit_gate(session_zid):
            if adapter.backend_name == 'sqlite' and not _sqlite_session_active(adapter, session_zid):
                self.evict_session_cache(session_zid)
                raise StructuredError(ErrorCode.NOT_FOUND, f"Session '{session_zid}' was deleted or trashed")
            if adapter.backend_name != 'sqlite' and not Path(path).exists():
                self.evict_session_cache(session_zid)
                raise StructuredError(ErrorCode.NOT_FOUND, f"Working TSV for session '{session_zid}' was deleted")
            if self._is_retext_superseded(session_zid, admitted_seq):
                return self._retext_superseded_payload(session_zid, admitted_seq, request_id)
            result = self._persist_retext_updates(
                session_zid, raw, provenance, req_zid, path, provider, translated, main, padded
            )
            self._record_committed_retext_seq(session_zid, admitted_seq)
            result['retext_seq'] = admitted_seq
            if request_id is not None:
                result['retext_request_id'] = request_id
            return self._publish_retext_result(result, main, language)

    def _execute_admitted_retext(
        self, adapter, session_zid, path, text, language, target, mode, records, req_zid, request_id,
    ):
        admitted_seq = self._admit_retext_request(session_zid)
        with self._active_session_op(session_zid):
            raw, provider = self._translate_retext(text, language, target, mode, req_zid)
            main, padded = self._align_retext(raw, records)
            provenance = getattr(raw, 'provenance', None) or f'live:{provider}'
            provider = provenance.removeprefix('live:')
            translated = format_translated_html(raw, text_mode=mode, text=text, config=self.config)
            return self._commit_and_publish_admitted_retext(
                adapter, session_zid, admitted_seq, raw, main, padded, provenance,
                req_zid, path, provider, translated, language, request_id,
            )

    @operation_preferences
    def retext_session(self, session_zid, language=None, text_mode='single', zid=None, request_id=None):
        session_zid = _validate_http_session_zid(session_zid, field_name="session_zid")
        request_id = validated_retext_request_id(request_id)
        req_zid = _validate_optional_http_zid(zid) or generate_unique_zid()
        language = _validate_optional_http_language(language) or self.config.get(SEC_SETTINGS, 'default_language', fallback='en')
        target = self.config.get(SEC_SETTINGS, 'default_target_language', fallback='ru')
        adapter = getattr(self, 'storage_adapter', None) or get_storage_adapter(self.config, self.resolved_paths)
        records = self._read_retext_sentences(adapter, session_zid)
        memo = self._retext_memo(session_zid)
        path = self._retext_path(adapter, session_zid, memo)
        text = self._read_retext_source(adapter, session_zid, memo, path, records)
        mode = 'multi' if records else text_mode
        return self._execute_admitted_retext(
            adapter, session_zid, path, text, language, target, mode, records, req_zid, request_id
        )

    def _publish_retext_result(self, result, sentences, language):
        rows = sort_session_data_rows(result['data_rows'], result['headers'], language, self.config, self.resolved_paths, role_fields=result['role_fields'])
        payload = {key: result[key] for key in ('status', 'session_zid', 'fingerprint', 'data_rows', 'translated_text', 'translatedText', 'text_provenance', 'textProvenance', 'active_text_provider')}
        payload.update(sentences=sentences, active_provider=result['active_text_provider'], rows=format_update_rows_dict(rows, result['headers'], result['role_fields']))
        if 'retext_request_id' in result:
            payload['retext_request_id'] = result['retext_request_id']
        if 'retext_seq' in result:
            payload['retext_seq'] = result['retext_seq']
        try:
            safe_write_update_js(result['tsv_path'], rows, result['headers'], result['role_fields'], stage='finished', status='success', source_text='', translated_text=result['translated_text'], sentences=sentences, zid=result['session_zid'], config=self.config, resolved_paths=self.resolved_paths, emit_controller=False, retext_request_id=result.get("retext_request_id"))
            self.emit_event(result['session_zid'], dict(payload, type='update', stage='translated_text'))
        except Exception as exc:
            raise StructuredError(ErrorCode.DESK_FAILED, 'Re-text committed; update delivery failed', details={'committed': True, 'retext_request_id': result.get('retext_request_id'), 'retext_seq': result.get('retext_seq'), 'session_zid': result['session_zid'], 'fingerprint': result['fingerprint'], 'recovery_url': f"/session/status?zid={result['session_zid']}&committed=1"}) from exc
        return payload

    @staticmethod
    def _apply_cache_provenances_locked(sess: Dict[str, Any], row_provenances: Optional[Dict[Any, Any]], merge_provenances: bool) -> None:
        if row_provenances is None:
            return
        if merge_provenances:
            sess.setdefault("row_provenances", {}).update(row_provenances)
        else:
            sess["row_provenances"] = dict(row_provenances)

    @staticmethod
    def _word_provenance_value(word: Any) -> str:
        raw = word.get("word_provenance") if isinstance(word, dict) else None
        return str(raw).strip() if raw else ""

    @classmethod
    def _restored_row_provenances(cls, restored: Dict[str, Any], row_count: int) -> Dict[Any, Any]:
        words = restored.get("words")
        if not isinstance(words, list) or len(words) != row_count:
            return {}
        provs: Dict[Any, Any] = {}
        for idx, word in enumerate(words):
            val = cls._word_provenance_value(word)
            if val:
                provs[idx] = val
                provs[str(idx)] = val
        return provs

    def _reload_sqlite_session_rows(self, adapter, session_zid: str):
        try:
            restored = adapter.restore_session(session_zid)
        except StructuredError as exc:
            if exc.error_code == ErrorCode.NOT_FOUND:
                self.evict_session_cache(session_zid)
                return _SESSION_DELETED
            return None
        headers, rows = reword.restored_manifest_rows(restored)
        row_list = [list(r) for r in rows]
        provs = self._restored_row_provenances(restored, len(row_list))
        return list(headers), row_list, canonical_sqlite_fingerprint(restored), provs

    @staticmethod
    def _reload_tsv_session_rows(adapter, session_zid: str, tsv_path, role_fields: Dict[str, str]):
        if not tsv_path or not Path(tsv_path).is_file():
            return None
        with adapter.file_lock(tsv_path):
            _, headers, rows = adapter.load_tsv_rows(tsv_path)
        fp = _session_fingerprint(adapter, session_zid, rows, headers, role_fields)
        return list(headers), [list(r) for r in rows], fp, None

    def _reload_authoritative_session_rows(self, adapter, session_zid: str, tsv_path, role_fields: Dict[str, str]):
        if getattr(adapter, 'backend_name', '') == 'sqlite':
            return self._reload_sqlite_session_rows(adapter, session_zid)
        return self._reload_tsv_session_rows(adapter, session_zid, tsv_path, role_fields)

    @staticmethod
    def _apply_session_extra_fields_locked(
        sess: Dict[str, Any], extra_fields: Optional[Dict[str, Any]], pop_keys: Tuple[str, ...],
    ) -> None:
        if extra_fields:
            sess.update(extra_fields)
        for key in pop_keys:
            sess.pop(key, None)

    def _store_session_cache_if_revision(
        self, session_zid: str, base_rev: int, headers: List[str], data_rows: List[List[str]], fingerprint: str,
        *, row_provenances: Optional[Dict[Any, Any]] = None, merge_provenances: bool = False,
        extra_fields: Optional[Dict[str, Any]] = None, pop_keys: Tuple[str, ...] = (),
    ) -> Tuple[Any, Optional[Dict[Any, Any]]]:
        with self._lock:
            sess = self.sessions.get(session_zid)
            if sess is None:
                return _SESSION_EVICTED, None
            cur_rev = self._session_revisions.get(session_zid, 0)
            if cur_rev != base_rev:
                return cur_rev, None
            sess["data_rows"] = data_rows
            if headers:
                sess["headers"] = headers
            sess["fingerprint"] = fingerprint
            self._apply_cache_provenances_locked(sess, row_provenances, merge_provenances)
            self._apply_session_extra_fields_locked(sess, extra_fields, pop_keys)
            self._bump_session_revision_locked(session_zid)
            return None, dict(sess.get("row_provenances", {}))

    @staticmethod
    def _is_evicted_session_deleted(adapter, session_zid: str) -> bool:
        return getattr(adapter, 'backend_name', '') == 'sqlite' and not _sqlite_session_active(adapter, session_zid)

    @staticmethod
    def _next_raced_provenances(auth_provs, cur_provs, cur_merge):
        if auth_provs is not None:
            return auth_provs, False
        return (cur_provs, True) if cur_merge else (None, True)

    @staticmethod
    def _cache_publish_result(
        headers: List[str], rows: List[List[str]], fingerprint: str,
        provs: Optional[Dict[Any, Any]], *, deleted: bool = False,
    ) -> _CachePublishResult:
        final_provs = {} if deleted else dict(provs or {})
        return _CachePublishResult(headers, rows, fingerprint, final_provs, deleted=deleted)

    def _publish_revision_guarded_cache(
        self, adapter, session_zid: str, base_rev: int, headers: List[str], data_rows: List[List[str]],
        fingerprint: str, role_fields: Dict[str, str], *, tsv_path=None,
        row_provenances: Optional[Dict[Any, Any]] = None, merge_provenances: bool = False,
        extra_fields: Optional[Dict[str, Any]] = None, pop_keys: Tuple[str, ...] = (),
    ) -> _CachePublishResult:
        expected_rev = base_rev
        cur_headers, cur_rows, cur_fp = headers, data_rows, fingerprint
        cur_provs, cur_merge, cur_extra = row_provenances, merge_provenances, extra_fields
        for _ in range(3):
            status, stored_provs = self._store_session_cache_if_revision(
                session_zid, expected_rev, cur_headers, cur_rows, cur_fp,
                row_provenances=cur_provs, merge_provenances=cur_merge,
                extra_fields=cur_extra, pop_keys=pop_keys,
            )
            if status is None:
                return self._cache_publish_result(cur_headers, cur_rows, cur_fp, stored_provs)
            if status is _SESSION_EVICTED:
                deleted = self._is_evicted_session_deleted(adapter, session_zid)
                return self._cache_publish_result(cur_headers, cur_rows, cur_fp, cur_provs, deleted=deleted)
            reloaded = self._reload_authoritative_session_rows(adapter, session_zid, tsv_path, role_fields)
            if reloaded is _SESSION_DELETED or reloaded is None:
                return self._cache_publish_result(
                    cur_headers, cur_rows, cur_fp, cur_provs, deleted=(reloaded is _SESSION_DELETED),
                )
            cur_headers, cur_rows, cur_fp, auth_provs = reloaded
            cur_provs, cur_merge = self._next_raced_provenances(auth_provs, cur_provs, cur_merge)
            cur_extra, expected_rev = None, status
        return self._cache_publish_result(cur_headers, cur_rows, cur_fp, cur_provs)

    @staticmethod
    def _resolve_role_col(headers: List[str], role_fields: Dict[str, str], role_key: str, fallback_col: str) -> int:
        mapped = role_fields.get(role_key)
        if mapped and mapped in headers:
            return headers.index(mapped)
        return headers.index(fallback_col) if fallback_col in headers else -1

    @staticmethod
    def _ensure_header_column(headers: List[str], data_rows: List[List[str]], field_name: str) -> int:
        if field_name not in headers:
            headers.append(field_name)
            for dr in data_rows:
                dr.append("")
        return headers.index(field_name)

    @staticmethod
    def _pad_row_to_col(row: List[str], col_idx: int) -> None:
        while len(row) <= col_idx:
            row.append("")

    @classmethod
    def _apply_enrichment_fields_to_row(cls, row: List[str], headers: List[str], data_rows: List[List[str]], enrich_dict: Dict[str, str]) -> bool:
        row_modified = False
        for field_name, val in enrich_dict.items():
            if not val or field_name == "word_provenance":
                continue
            col_idx = cls._ensure_header_column(headers, data_rows, field_name)
            cls._pad_row_to_col(row, col_idx)
            if is_unfinished_translation(row[col_idx]):
                row[col_idx] = str(val)
                row_modified = True
        return row_modified

    @classmethod
    def _apply_enrichment_to_disk_rows(
        cls, disk_rows: List[List[str]], disk_headers: List[str], col_lemma: int, col_tok: int,
        enriched_lemmas: Dict[str, Dict[str, str]],
    ) -> Tuple[Dict[Any, Any], bool]:
        allow_alias = progressive._row_token_aliases_safe(disk_rows, col_tok)
        disk_provs: Dict[Any, Any] = {}
        modified = False
        for row_id, row in enumerate(disk_rows):
            if len(row) <= col_lemma:
                continue
            enrich_dict = enriched_lemmas.get(row[col_lemma].strip())
            if enrich_dict and cls._apply_enrichment_fields_to_row(row, disk_headers, disk_rows, enrich_dict):
                modified = True
                prov_val = enrich_dict.get("word_provenance", "live:intellifiller")
                progressive._record_row_provenance(row, row_id, col_tok, prov_val, disk_provs, allow_token_alias=allow_alias)
        return disk_provs, modified

    def _merge_enrichment_tsv_locked(self, storage_adapter, sib_zid: str, sib_tsv, enriched_lemmas: Dict[str, Dict[str, str]], role_fields: Dict[str, str]):
        with self._session_io_gate(sib_zid), storage_adapter.file_lock(sib_tsv):
            comments, disk_headers, disk_rows = storage_adapter.load_tsv_rows(sib_tsv)
            col_lemma = self._resolve_role_col(disk_headers, role_fields, 'lemma', 'WordSource')
            if col_lemma == -1:
                return disk_headers, disk_rows, {}, False
            col_tok = disk_headers.index("TokenOrder") if "TokenOrder" in disk_headers else -1
            disk_provs, modified = self._apply_enrichment_to_disk_rows(disk_rows, disk_headers, col_lemma, col_tok, enriched_lemmas)
            if modified:
                storage_adapter.save_tsv_rows_safely(sib_tsv, comments, disk_headers, disk_rows)
            return disk_headers, disk_rows, disk_provs, modified

    @classmethod
    def _apply_translation_to_row(cls, row: List[str], col_lemma: int, col_word_dest: int, lemma_translations: Dict[str, str]) -> Optional[str]:
        if len(row) <= col_lemma:
            return None
        lemma_val = row[col_lemma].strip()
        trans_val = lemma_translations.get(lemma_val)
        if not trans_val or is_unfinished_translation(trans_val):
            return None
        cls._pad_row_to_col(row, col_word_dest)
        if not is_unfinished_translation(row[col_word_dest]):
            return None
        row[col_word_dest] = trans_val
        return lemma_val

    @classmethod
    def _apply_translations_to_disk_rows(
        cls, disk_rows: List[List[str]], col_lemma: int, col_dest: int,
        lemma_translations: Dict[str, str], lemma_provenances: Optional[Dict[str, str]],
    ) -> Tuple[Dict[Any, Any], bool]:
        disk_provs: Dict[Any, Any] = {}
        modified = False
        for row_idx, row in enumerate(disk_rows):
            lemma_val = cls._apply_translation_to_row(row, col_lemma, col_dest, lemma_translations)
            if lemma_val is not None:
                modified = True
                prov = (lemma_provenances or {}).get(lemma_val)
                if prov:
                    disk_provs[row_idx] = prov
                    disk_provs[str(row_idx)] = prov
        return disk_provs, modified

    def _merge_translations_tsv_locked(self, storage_adapter, sib_zid: str, sib_tsv, lemma_translations: Dict[str, str], lemma_provenances: Optional[Dict[str, str]], role_fields: Dict[str, str]):
        with self._session_io_gate(sib_zid), storage_adapter.file_lock(sib_tsv):
            comments, disk_headers, disk_rows = storage_adapter.load_tsv_rows(sib_tsv)
            col_lemma = self._resolve_role_col(disk_headers, role_fields, 'lemma', 'WordSource')
            col_dest = self._resolve_role_col(disk_headers, role_fields, 'word_translation', 'WordDestination')
            if col_lemma == -1 or col_dest == -1:
                return disk_headers, disk_rows, {}, False
            disk_provs, modified = self._apply_translations_to_disk_rows(disk_rows, col_lemma, col_dest, lemma_translations, lemma_provenances)
            if modified:
                storage_adapter.save_tsv_rows_safely(sib_tsv, comments, disk_headers, disk_rows)
            return disk_headers, disk_rows, disk_provs, modified

    @classmethod
    def _apply_retry_map_to_disk_rows(
        cls, disk_rows: List[List[str]], target_indices: List[int], col_lemma: int, col_dest: int,
        translated_map: Dict[str, str],
    ) -> None:
        if col_lemma == -1:
            return
        for row_idx in target_indices:
            if not (0 <= row_idx < len(disk_rows)) or len(disk_rows[row_idx]) <= col_lemma:
                continue
            t_val = translated_map.get(disk_rows[row_idx][col_lemma].strip())
            if t_val and str(t_val).strip():
                cls._pad_row_to_col(disk_rows[row_idx], col_dest)
                disk_rows[row_idx][col_dest] = t_val

    def _merge_retry_tsv_locked(self, storage_adapter, session_zid: str, tsv_path, target_indices: List[int], translated_map: Dict[str, str], role_fields: Dict[str, str]):
        with self._session_io_gate(session_zid), storage_adapter.file_lock(tsv_path):
            comments, disk_headers, disk_rows = storage_adapter.load_tsv_rows(tsv_path)
            col_lemma = self._resolve_role_col(disk_headers, role_fields, 'lemma', 'WordSource')
            col_dest = self._resolve_role_col(disk_headers, role_fields, 'word_translation', 'WordDestination')
            if col_dest == -1:
                col_dest = self._ensure_header_column(disk_headers, disk_rows, role_fields.get('word_translation', 'WordDestination'))
            self._apply_retry_map_to_disk_rows(disk_rows, target_indices, col_lemma, col_dest, translated_map)
            storage_adapter.save_tsv_rows_safely(tsv_path, comments, disk_headers, disk_rows)
            return comments, disk_headers, disk_rows

    @staticmethod
    def _tsv_row_lemma_key(row: List[str], key: Any, col_lemma: int) -> str:
        if len(key) >= 3:
            return str(key[2]).strip().lower()
        if col_lemma != -1 and len(row) > col_lemma:
            return str(row[col_lemma]).strip().lower()
        return ""

    @classmethod
    def _index_tsv_classification_rows(
        cls, disk_rows: List[List[str]], disk_headers: List[str], disk_keys: List[Any], role_fields: Dict[str, str],
    ) -> Tuple[Dict[Tuple[str, str, str], int], Dict[Tuple[str, str], int]]:
        col_lemma = cls._resolve_role_col(disk_headers, role_fields, 'lemma', 'WordSource')
        by_triple: Dict[Tuple[str, str, str], int] = {}
        coord_counts: Dict[Tuple[str, str], int] = {}
        coord_first: Dict[Tuple[str, str], int] = {}
        for idx, key in enumerate(disk_keys):
            coord = (str(key[0]), str(key[1]))
            coord_counts[coord] = coord_counts.get(coord, 0) + 1
            coord_first[coord] = idx
            lemma = cls._tsv_row_lemma_key(disk_rows[idx], key, col_lemma)
            if lemma:
                by_triple[(coord[0], coord[1], lemma)] = idx
        by_coord = {coord: idx for coord, idx in coord_first.items() if coord_counts[coord] == 1}
        return by_triple, by_coord

    @staticmethod
    def _resolve_classification_row_idx(
        upd: Dict[str, Any], by_triple: Dict[Tuple[str, str, str], int], by_coord: Dict[Tuple[str, str], int],
    ) -> Optional[int]:
        sent = str(upd.get("sentence_index"))
        tok = str(upd.get("token_order"))
        target_lemma = str(upd.get("target_lemma") or "").strip().lower()
        if target_lemma:
            return by_triple.get((sent, tok, target_lemma))
        return by_coord.get((sent, tok))

    def _merge_reword_classification_tsv_locked(self, storage_adapter, session_zid: str, tsv_path, class_updates: List[Dict[str, Any]], role_fields: Dict[str, str]):
        with self._session_io_gate(session_zid), storage_adapter.file_lock(tsv_path):
            comments, disk_headers, disk_rows = storage_adapter.load_tsv_rows(tsv_path)
            sent_field = role_fields.get('sentence_index', 'SentenceSourceIndex')
            disk_keys = reword.row_keys(disk_rows, disk_headers, sent_field, lemma_field=role_fields.get('lemma'))
            by_triple, by_coord = self._index_tsv_classification_rows(disk_rows, disk_headers, disk_keys, role_fields)
            for upd in class_updates:
                col_name = upd.get("field")
                idx = self._resolve_classification_row_idx(upd, by_triple, by_coord)
                if idx is not None and col_name in disk_headers:
                    col_idx = disk_headers.index(col_name)
                    self._pad_row_to_col(disk_rows[idx], col_idx)
                    disk_rows[idx][col_idx] = upd["value"]
            storage_adapter.save_tsv_rows_safely(tsv_path, comments, disk_headers, disk_rows)
            return comments, disk_headers, disk_rows

    @staticmethod
    def _remap_surviving_selection(ordered_keys, selection):
        selected_key_set = set(selection.keys)
        surviving_rows = [idx for idx, key in enumerate(ordered_keys) if key in selected_key_set]
        surviving_keys = {idx: key for idx, key in enumerate(ordered_keys) if key in selected_key_set}
        return surviving_rows, surviving_keys

    @staticmethod
    def _sanitize_reconciled_row(key, row, orig_by_key, original_headers, output_headers, source_field):
        orig_row = orig_by_key.get(key)
        src_idx = original_headers.index(source_field) if (orig_row is not None and source_field in original_headers) else -1
        return [
            orig_row[src_idx] if (name == source_field and src_idx != -1 and len(orig_row) > src_idx)
            else sanitize_bracketed_field(val)
            for name, val in zip(output_headers, row)
        ]

    @classmethod
    def _reconcile_sqlite_drifted_rows(
        cls, original_rows, original_headers, output_rows, output_headers, orig_keys, out_keys, role_fields, selection,
    ):
        orig_by_key = dict(zip(orig_keys, original_rows))
        out_by_key = dict(zip(out_keys, output_rows))
        ordered_keys = [k for k in orig_keys if k in out_by_key] + [k for k in out_keys if k not in orig_by_key]
        source_field = role_fields.get('sentence', 'SentenceSource')
        reconciled_rows = [
            cls._sanitize_reconciled_row(k, out_by_key[k], orig_by_key, original_headers, output_headers, source_field)
            for k in ordered_keys
        ]
        surviving_rows, surviving_keys = cls._remap_surviving_selection(ordered_keys, selection)
        return output_headers, reconciled_rows, surviving_rows, surviving_keys

    @classmethod
    def _reconcile_post_commit_reword_rows(cls, original_rows, original_headers, output_rows, output_headers, role_fields, selection, is_sqlite: bool):
        sent_field = role_fields.get('sentence_index', 'SentenceSourceIndex')
        lemma_field = role_fields.get('lemma')
        orig_keys = reword.row_keys(original_rows, original_headers, sent_field, lemma_field=lemma_field)
        out_keys = reword.row_keys(output_rows, output_headers, sent_field, lemma_field=lemma_field) if is_sqlite else orig_keys
        if not is_sqlite or set(out_keys) == set(orig_keys):
            output = checked_provider_rows(original_rows, original_headers, output_rows, output_headers, role_fields)
            return output_headers, [output[key] for key in orig_keys], list(selection.rows), dict(zip(selection.rows, selection.keys))
        if not out_keys:
            return output_headers, [], [], {}
        return cls._reconcile_sqlite_drifted_rows(
            original_rows, original_headers, output_rows, output_headers, orig_keys, out_keys, role_fields, selection,
        )

    def propagate_enrichment_to_siblings(
        self,
        enriched_lemmas: Dict[str, Dict[str, str]],
        exclude_session_zid: Optional[str] = None,
        language: str = "en",
    ):
        """
        Propagates newly enriched lemma fields (WordDestination, WordSourceIPA, WordSourceMorphologyAI)
        simultaneously to all active sibling sessions and their subscribers.
        """
        if not enriched_lemmas:
            return

        storage_adapter = getattr(self, 'storage_adapter', None) or get_storage_adapter(self.config, self.resolved_paths)
        is_sqlite = getattr(storage_adapter, 'backend_name', '') == 'sqlite'
        results_dir = resolve_results_dir(self.resolved_paths, self.config)

        with self._lock:
            sibling_zids = [z for z in self.sessions.keys() if z != exclude_session_zid]

        for sib_zid in sibling_zids:
            with self._lock:
                sess = self.sessions.get(sib_zid)
                if not sess:
                    continue
                sess_lang = sess.get("language") or language
                if sess_lang != language:
                    continue
                base_rev = self._session_revisions.get(sib_zid, 0)
                data_rows = [list(r) for r in sess.get("data_rows", [])]
                headers = list(sess.get("headers", []))
                role_fields = dict(sess.get("role_fields", {}))
                sib_row_provs = dict(sess.get("row_provenances", {}))

            if not data_rows or not headers:
                continue

            col_lemma = headers.index(role_fields['lemma']) if 'lemma' in role_fields and role_fields['lemma'] in headers else (headers.index('WordSource') if 'WordSource' in headers else -1)
            if col_lemma == -1:
                continue

            col_token_order = headers.index("TokenOrder") if "TokenOrder" in headers else -1
            allow_alias = progressive._row_token_aliases_safe(data_rows, col_token_order)

            stored_session = storage_adapter.db.get_session(sib_zid, include_deleted=True) if is_sqlite else None
            if is_sqlite and stored_session is not None and stored_session.get("deleted_at") is not None:
                self.evict_session_cache(sib_zid)
                continue
            keys = reword.row_keys(
                data_rows, headers, role_fields.get('sentence_index', 'SentenceSourceIndex'),
                lemma_field=role_fields.get('lemma'),
            ) if stored_session else None
            updates = []
            added_provs: Dict[Any, Any] = {}
            modified = False
            for row_id, row in enumerate(data_rows):
                if len(row) <= col_lemma:
                    continue
                lemma_val = row[col_lemma].strip()
                if lemma_val in enriched_lemmas:
                    enrich_dict = enriched_lemmas[lemma_val]
                    row_modified = False
                    for field_name, val in enrich_dict.items():
                        if not val or field_name == "word_provenance":
                            continue
                        if field_name not in headers:
                            headers.append(field_name)
                            for dr in data_rows:
                                dr.append("")
                        col_idx = headers.index(field_name)
                        while len(row) <= col_idx:
                            row.append("")
                        if is_unfinished_translation(row[col_idx]):
                            row[col_idx] = str(val)
                            if keys is not None:
                                updates.append(dict(
                                    sentence_index=keys[row_id][0], token_order=keys[row_id][1],
                                    target_lemma=lemma_val, field=field_name, value=str(val),
                                ))
                            row_modified = True
                            modified = True

                    if row_modified:
                        prov_val = enrich_dict.get("word_provenance", "live:intellifiller")
                        if keys is not None:
                            updates.append(dict(
                                sentence_index=keys[row_id][0], token_order=keys[row_id][1],
                                target_lemma=lemma_val, field='word_provenance', value=prov_val,
                            ))
                        progressive._record_row_provenance(
                            row, row_id, col_token_order, prov_val, added_provs, allow_token_alias=allow_alias,
                        )
                        progressive._record_row_provenance(
                            row, row_id, col_token_order, prov_val, sib_row_provs, allow_token_alias=allow_alias,
                        )

            if modified:
                sib_tsv = None
                if is_sqlite:
                    if updates:
                        try:
                            storage_adapter.batch_update_words(session_zid=sib_zid, updates_list=updates, zid=sib_zid)
                        except (StructuredError, QuerySecurityError) as exc:
                            if getattr(exc, "error_code", None) in (ErrorCode.ROW_STALE, "ROW_STALE"):
                                self.evict_session_cache(sib_zid)
                                logger.debug("Skipping trashed sibling %s during enrichment propagation", sib_zid)
                                continue
                            raise
                else:
                    sib_tsv = find_working_tsv(results_dir, sib_zid, sess_lang, storage_adapter=storage_adapter)
                    if sib_tsv:
                        headers, data_rows, disk_provs, _ = self._merge_enrichment_tsv_locked(
                            storage_adapter, sib_zid, sib_tsv, enriched_lemmas, role_fields,
                        )
                        added_provs = dict(disk_provs)
                        sib_row_provs.update(disk_provs)

                new_fp = _session_fingerprint(storage_adapter, sib_zid, data_rows, headers, role_fields)
                pub = self._publish_revision_guarded_cache(
                    storage_adapter, sib_zid, base_rev, headers, data_rows, new_fp, role_fields,
                    tsv_path=sib_tsv, row_provenances=added_provs or None, merge_provenances=True,
                )
                if pub.deleted:
                    continue
                headers, data_rows, new_fp, sib_row_provs = pub.headers, pub.rows, pub.fingerprint, pub.row_provenances

                structured_rows = format_update_rows_dict(data_rows, headers, role_fields, row_provenances=sib_row_provs)
                self.emit_event(sib_zid, {
                    "type": "update",
                    "stage": "enrichment",
                    "status": "success",
                    "fingerprint": new_fp,
                    "rows": structured_rows,
                    "row_provenances": sib_row_provs,
                    "rowProvenances": sib_row_provs,
                })

    def _commit_progressive_enrichment_sqlite(
        self, storage_adapter, queue, session_zid, generation,
        changes, selection, roles, rows, headers, source, req_zid,
    ) -> bool:
        with storage_adapter.db.transaction(zid=req_zid) as conn:
            active = conn.execute(
                'SELECT 1 FROM sessions WHERE zid = ? AND deleted_at IS NULL',
                (session_zid,),
            ).fetchone()
            if active is None:
                raise StructuredError(
                    ErrorCode.NOT_FOUND,
                    f'Session {session_zid} was deleted before enrichment commit',
                )
            with queue._lock:
                if generation is not None and queue._progressive_generations.get(session_zid) != generation:
                    return False
            commit_reword_sqlite(
                storage_adapter, session_zid, changes, selection, roles,
                rows, headers, source, self.config, req_zid, connection=conn,
            )
        return True

    def _prepare_progressive_sqlite_batch(
        self, storage_adapter, session_zid, mapping, selection, prompt_name, lang, target_lang,
    ):
        restored = storage_adapter.restore_session(session_zid)
        sql_headers, sql_rows = reword.restored_manifest_rows(restored)
        sql_roles = get_role_fields(mapping, sql_headers)
        sql_lang = restored.get('source_language') or lang
        sql_target = restored.get('target_language') or target_lang
        sql_rows = sort_session_data_rows(
            sql_rows, sql_headers, sql_lang, self.config, self.resolved_paths, role_fields=sql_roles,
        )
        sql_source = restored.get('source_text', '')
        sql_row_word_ids = align_sqlite_row_word_ids(sql_rows, sql_headers, sql_roles, restored.get('words') or [])
        sql_selection = resolve_reword_request(
            sql_rows, sql_headers, sql_roles, sql_source, self.config,
            targets=reword_descriptors(selection), visual_indices=list(selection.visuals),
            row_word_ids=sql_row_word_ids,
        )
        scratch = reword_scratch_rows(sql_rows, sql_headers, sql_roles, sql_selection, sql_source)
        batch = _enrichment_core.canonical_batch(scratch, sql_headers, sql_selection)
        base_dir = self.resolved_paths.get('base_dir') if isinstance(self.resolved_paths, dict) else None
        request_key = _enrichment_core.progressive_request_key(
            batch, prompt_name, sql_lang, sql_target, self.config, roles=sql_roles, base_dir=base_dir,
        )
        return sql_headers, sql_rows, sql_roles, sql_lang, sql_source, sql_selection, batch, request_key

    def _reword_progressive_sqlite(
        self, storage_adapter, session_zid, mapping, selection, prompt_name, lang, target_lang,
        req_zid, progressive_generation, progressive_queue,
    ) -> bool:
        queue = progressive_queue or self.enrichment_queue
        if queue._is_progressive_superseded(session_zid, progressive_generation):
            return False
        (
            sql_headers, sql_rows, sql_roles, sql_lang, sql_source, sql_selection, batch, request_key,
        ) = self._prepare_progressive_sqlite_batch(
            storage_adapter, session_zid, mapping, selection, prompt_name, lang, target_lang,
        )
        base_dir = self.resolved_paths.get('base_dir') if isinstance(self.resolved_paths, dict) else None
        try:
            patches_by_pos = queue.enrich_progressive_batch(
                request_key=request_key, batch=batch, prompt=prompt_name, language=sql_lang,
                config=self.config, session_zid=session_zid, generation=progressive_generation,
                zid=req_zid, trace_id=f"{req_zid}:progressive:enrichment", roles=sql_roles, base_dir=base_dir,
            )
        except concurrent.futures.CancelledError:
            if queue._is_progressive_superseded(session_zid, progressive_generation):
                return False
            raise
        changes = _enrichment_core.subscriber_changes(
            sql_selection, sql_roles, patches_by_pos, sanitize=sanitize_bracketed_field,
        )
        return self._commit_progressive_enrichment_sqlite(
            storage_adapter, queue, session_zid, progressive_generation,
            changes, sql_selection, sql_roles, sql_rows, sql_headers, sql_source, req_zid,
        )

    def _can_publish_progressive_reword(self, storage_adapter, is_sqlite, queue, session_zid, generation) -> bool:
        if is_sqlite and not _sqlite_session_active(storage_adapter, session_zid):
            return False
        return not queue._is_progressive_superseded(session_zid, generation)

    def _commit_reconciled_progressive_reword(
        self, session_zid, reloaded, existing_row_provs, queue, generation, raced_rev,
    ) -> bool:
        auth_headers, auth_rows, auth_fp, auth_provs = reloaded
        with queue._lock:
            if generation is not None and queue._progressive_generations.get(session_zid) != generation:
                return False
            with self._lock:
                if self._session_revisions.get(session_zid, 0) == raced_rev:
                    self._store_reword_session_locked(
                        session_zid, auth_rows, auth_headers, auth_fp, auth_provs,
                    )
        return True

    def _try_store_progressive_reword(
        self, session_zid, data_rows, headers, new_fp, existing_row_provs, queue, generation, base_rev,
        *, merge_provenances: bool = False,
    ) -> Tuple[Optional[bool], Optional[int]]:
        with queue._lock:
            if generation is not None and queue._progressive_generations.get(session_zid) != generation:
                return False, None
            with self._lock:
                cur_rev = self._session_revisions.get(session_zid, 0)
                if base_rev is None or cur_rev == base_rev:
                    self._store_reword_session_locked(
                        session_zid, data_rows, headers, new_fp, existing_row_provs,
                        merge_provenances=merge_provenances,
                    )
                    return True, None
                return None, cur_rev

    def _cache_progressive_reword_state(
        self, session_zid, data_rows, headers, new_fp, existing_row_provs,
        queue, generation, base_rev, storage_adapter, tsv_path, role_fields,
        *, merge_provenances: bool = False,
    ) -> bool:
        outcome, raced_rev = self._try_store_progressive_reword(
            session_zid, data_rows, headers, new_fp, existing_row_provs, queue, generation, base_rev,
            merge_provenances=merge_provenances,
        )
        if outcome is not None:
            return outcome
        if storage_adapter is None:
            return True
        reloaded = self._reload_authoritative_session_rows(storage_adapter, session_zid, tsv_path, role_fields or {})
        if reloaded is _SESSION_DELETED:
            return False
        if reloaded is None:
            return True
        return self._commit_reconciled_progressive_reword(
            session_zid, reloaded, existing_row_provs, queue, generation, raced_rev,
        )

    def _cache_reword_session_state(
        self, session_zid, data_rows, headers, new_fp, existing_row_provs,
        progressive_automatic, queue, generation,
        *, base_rev=None, storage_adapter=None, tsv_path=None, role_fields=None,
        merge_provenances: bool = False,
    ) -> bool:
        if not progressive_automatic:
            if base_rev is not None and storage_adapter is not None:
                pub = self._publish_revision_guarded_cache(
                    storage_adapter, session_zid, base_rev, headers, data_rows, new_fp, role_fields or {},
                    tsv_path=tsv_path, row_provenances=existing_row_provs, merge_provenances=merge_provenances,
                )
                return not pub.deleted
            with self._lock:
                self._store_reword_session_locked(
                    session_zid, data_rows, headers, new_fp, existing_row_provs,
                    merge_provenances=merge_provenances,
                )
            return True
        return self._cache_progressive_reword_state(
            session_zid, data_rows, headers, new_fp, existing_row_provs,
            queue, generation, base_rev, storage_adapter, tsv_path, role_fields,
            merge_provenances=merge_provenances,
        )

    def _store_reword_session_locked(
        self, session_zid, data_rows, headers, new_fp, existing_row_provs, *, merge_provenances: bool = False,
    ):
        if session_zid in self.sessions:
            self.sessions[session_zid]["data_rows"] = data_rows
            self.sessions[session_zid]["fingerprint"] = new_fp
            self._apply_cache_provenances_locked(self.sessions[session_zid], existing_row_provs, merge_provenances)
            self.sessions[session_zid]['headers'] = headers
            self._bump_session_revision_locked(session_zid)

    @staticmethod
    def _reword_lemma_col(headers: List[str], role_fields: Dict[str, str]) -> int:
        lemma_col = role_fields.get('lemma')
        return headers.index(lemma_col) if lemma_col and lemma_col in headers else -1

    def _align_sqlite_reword_state(
        self, storage_adapter, session_zid: str, data_rows, headers, role_fields, mapping, lang: str,
    ):
        restored = storage_adapter.restore_session(session_zid)
        restored_words = restored.get('words') or []
        row_word_ids = align_sqlite_row_word_ids(data_rows, headers, role_fields, restored_words)
        if len(data_rows) != len(restored_words) or any(wid is None for wid in row_word_ids):
            fresh_headers, fresh_rows = reword.restored_manifest_rows(restored)
            headers = list(fresh_headers)
            role_fields = get_role_fields(mapping, headers)
            data_rows = sort_session_data_rows(
                [list(r) for r in fresh_rows], headers, lang,
                self.config, self.resolved_paths, role_fields=role_fields,
            )
            row_word_ids = align_sqlite_row_word_ids(data_rows, headers, role_fields, restored_words)
        return restored, data_rows, headers, role_fields, row_word_ids

    @operation_preferences
    def reword_session(
        self,
        session_zid: str,
        selected_rows: Optional[List[int]] = None,
        prompt: Optional[str] = None,
        language: Optional[str] = None,
        zid: Optional[str] = None,
        token_orders: Optional[List[Any]] = None,
        target_coordinates: Optional[List[Any]] = None,
        visual_indices: Optional[List[Any]] = None,
        sentence_idx: Optional[int] = None,
        progressive_automatic: bool = False,
        progressive_generation: Optional[int] = None,
        progressive_queue: Optional[Any] = None,
    ) -> Dict[str, Any]:
        session_zid = _validate_http_session_zid(session_zid, field_name="session_zid")
        language = _validate_optional_http_language(language)
        try:
            reword.validate_session_targets(session_zid, target_coordinates)
        except ValueError as exc:
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, str(exc)) from exc
        req_zid = _validate_optional_http_zid(zid) or generate_unique_zid()
        if sentence_idx is not None:
            try:
                sentence_idx = reword.index_value(sentence_idx)
            except reword.InvalidRewordTarget as exc:
                raise StructuredError(ErrorCode.INVALID_PAYLOAD, str(exc)) from exc
        lang = language or self.config.get(SEC_SETTINGS, 'default_language', fallback='en')
        reject_undetermined_language(language, context="reword")
        reject_undetermined_language(lang, context="reword")
        target_lang = self.config.get(SEC_SETTINGS, 'default_target_language', fallback='ru') if self.config else 'ru'
        prompt_name = prompt or self.config.get(SEC_LANGUAGES, f"{lang}_prompt", fallback="")
        provider = self.config.get(SEC_PIPELINE, 'lemma_reprocess_provider', fallback='intellifiller') if self.config else 'intellifiller'
        provider = (provider or 'intellifiller').strip().lower()

        storage_adapter = getattr(self, 'storage_adapter', None) or get_storage_adapter(self.config, self.resolved_paths)
        is_sqlite = (getattr(storage_adapter, 'backend_name', '') == 'sqlite')

        results_dir = resolve_results_dir(self.resolved_paths, self.config)
        tsv_path = (
            session_zid
            if is_sqlite
            else find_working_tsv(results_dir, session_zid, lang, storage_adapter=storage_adapter, allow_direct_path=False)
        )
        if not tsv_path:
            tsv_path = results_dir / f"{session_zid}.{lang}.tsv"

        if not is_sqlite and (not tsv_path or not tsv_path.exists()):
            raise StructuredError(ErrorCode.DESK_FAILED, f"Working TSV file not found for session {session_zid}")

        with storage_adapter.file_lock(tsv_path):
            comments, headers, data_rows = storage_adapter.load_tsv_rows(tsv_path)

        mapping = _load_controller_mapping(self.resolved_paths['anki_mapping_file'])
        role_fields = get_role_fields(mapping, headers)
        # Preserve the active render's row order only for a complete row snapshot.
        # Status delivery may cache projected rows without its headers contract.
        with self._lock:
            base_rev = self._session_revisions.get(session_zid, 0)
            cached_lang = self.sessions.get(session_zid, {}).get("language")
            if session_zid in self.sessions and self.sessions[session_zid].get("data_rows") and self.sessions[session_zid].get("headers"):
                data_rows = [list(r) for r in self.sessions[session_zid]["data_rows"]]
                headers = list(self.sessions[session_zid]['headers'])
                role_fields = get_role_fields(mapping, headers)
            else:
                data_rows = sort_session_data_rows(data_rows, headers, lang, self.config, self.resolved_paths, role_fields=role_fields)
        reject_undetermined_language(cached_lang, context="reword")
        for comment in (comments or []):
            if "language=" in str(comment):
                comment_lang = str(comment).split("language=")[-1].strip().split()[0]
                reject_undetermined_language(comment_lang, context="reword")
                break

        col_lemma = self._reword_lemma_col(headers, role_fields)
        existing_row_provs = {}
        source_text = ''
        with self._lock:
            if session_zid in self.sessions:
                existing_row_provs = dict(self.sessions[session_zid].get("row_provenances", {}))
                source_text = self.sessions[session_zid].get('text', '')
        row_word_ids = None
        restored_words = []
        if is_sqlite:
            restored, data_rows, headers, role_fields, row_word_ids = self._align_sqlite_reword_state(
                storage_adapter, session_zid, data_rows, headers, role_fields, mapping, lang,
            )
            col_lemma = self._reword_lemma_col(headers, role_fields)
            reject_undetermined_language(
                restored.get('source_language') or (restored.get('session') or {}).get('source_language'),
                context="reword",
            )
            source_text = restored.get('source_text', '')
            restored_words = restored.get('words') or []
        try:
            selection = resolve_reword_request(data_rows, headers, role_fields, source_text, self.config,
                targets=target_coordinates, selected_rows=selected_rows, token_orders=token_orders,
                visual_indices=visual_indices, row_word_ids=row_word_ids)
        except ValueError as exc:
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, str(exc)) from exc
        expected_owners = capture_sqlite_reword_owners(selection, restored_words) if is_sqlite else {}
        skipped = _reword_skip(provider, selection, data_rows, col_lemma)
        if skipped:
            reason, message = skipped
            return {'status': 'success', 'outcome': 'skipped', 'reason': reason, 'message': message,
                    'affected_count': 0, 'session_zid': session_zid, 'trace_id': req_zid + ':reword',
                    'rows': format_update_rows_dict(data_rows, headers, role_fields,
                                                   row_provenances=existing_row_provs)}
        selected_row_indices = set(selection.rows)
        selected_keys = dict(zip(selection.rows, selection.keys))
        affected_count = len(selection.rows)
        is_master_overview = sentence_idx is None or sentence_idx == 0

        new_reword_provs: Dict[Any, Any] = {}
        if selected_row_indices and provider != 'none':
            reword_prov_tag = f"live:{provider}"
            for r_idx in selected_row_indices:
                new_reword_provs[r_idx] = reword_prov_tag
                new_reword_provs[str(r_idx)] = reword_prov_tag

            existing_row_provs.update(new_reword_provs)

        enriched_lemma_map: Dict[str, Dict[str, str]] = {}
        eff_progressive_queue = progressive_queue or self.enrichment_queue
        if selected_row_indices and provider != 'none':
            if provider == 'intellifiller':
                try:
                    original_rows, original_headers = data_rows, headers
                    if is_sqlite and progressive_automatic:
                        committed = self._reword_progressive_sqlite(
                            storage_adapter, session_zid, mapping, selection, prompt_name, lang, target_lang,
                            req_zid, progressive_generation, eff_progressive_queue,
                        )
                        if not committed:
                            return {"status": "superseded", "session_zid": session_zid}
                        _, output_headers, output_rows = storage_adapter.load_tsv_rows(tsv_path)
                    elif is_sqlite:
                        success = storage_adapter.enrich_session_intellifiller(
                            session_zid=session_zid, prompt_name=prompt_name, reprocess=True,
                            zid=req_zid, target_coordinates=reword_descriptors(selection),
                            visual_indices=list(selection.visuals))
                        if not success:
                            raise StructuredError(ErrorCode.DESK_FAILED, 'Re-word provider failed')
                        _, output_headers, output_rows = storage_adapter.load_tsv_rows(tsv_path)
                    else:
                        output_headers, output_rows = enrich_reword_tsv(
                            tsv_path, comments, headers, data_rows, role_fields, selection, source_text,
                            prompt_name, self.config, self.resolved_paths, run_headless_intellifiller, req_zid)
                    headers, data_rows, surviving_rows, surviving_keys = self._reconcile_post_commit_reword_rows(
                        original_rows, original_headers, output_rows, output_headers, role_fields, selection, is_sqlite,
                    )
                    col_lemma = self._reword_lemma_col(headers, role_fields)
                    selected_row_indices = set(surviving_rows)
                    selected_keys = surviving_keys
                    affected_count = len(surviving_rows)
                    if not progressive_automatic:
                        for index in surviving_rows:
                            row = data_rows[index]
                            if col_lemma == -1 or len(row) <= col_lemma:
                                continue
                            lemma = row[col_lemma].strip()
                            item = {}
                            for role, field in [('word_translation', 'WordDestination'), ('ipa', 'WordSourceIPA'),
                                                ('morphology', 'WordSourceMorphologyAI'), ('pos', 'WordSourcePOS'),
                                                ('gender', 'WordSourceGender')]:
                                column = role_fields.get(role, field)
                                if column in headers and row[headers.index(column)].strip():
                                    item[field] = row[headers.index(column)].strip()
                            if item:
                                item['word_provenance'] = 'live:intellifiller'
                                self.enrichment_queue.set_cached(lemma, lang, item)
                                enriched_lemma_map[lemma] = item
                except StructuredError:
                    raise
                except Exception as exc:
                    base_dir = self.resolved_paths.get('base_dir') if isinstance(self.resolved_paths, dict) else None
                    raise _reword_failure(exc, self.config, data_rows, source_text, req_zid + ':reword', base_dir=base_dir) from exc

                # Propagate newly enriched lemmas to open sibling sessions strictly if Master Overview explicit Re-word
                if not progressive_automatic and enriched_lemma_map and is_master_overview:
                    self.propagate_enrichment_to_siblings(enriched_lemma_map, exclude_session_zid=session_zid, language=lang)
            else:
                # Fast-path machine translation (deepl, google, argos, combined, etc.)
                try:
                    lemmas_to_translate = []
                    for r_idx in selected_row_indices:
                        if r_idx < len(data_rows):
                            row = data_rows[r_idx]
                            if col_lemma != -1 and len(row) > col_lemma and row[col_lemma].strip():
                                lemmas_to_translate.append(row[col_lemma].strip())

                    translated_map: Dict[str, str] = {}
                    translated_provenances: Dict[str, str] = {}
                    if lemmas_to_translate:
                        lemmas_unique = list(dict.fromkeys(lemmas_to_translate))
                        provider_to_use = 'combined' if provider == 'combined' else provider
                        chunk_size = 15
                        if self.config and hasattr(self.config, 'getint'):
                            chunk_size = self.config.getint(SEC_TRANSLATION, 'lemma_batch_size', fallback=15)
                        if chunk_size <= 0:
                            chunks = [list(lemmas_unique)]
                        else:
                            chunks = [lemmas_unique[i:i + chunk_size] for i in range(0, len(lemmas_unique), chunk_size)]
                        for chunk in chunks:
                            chunk_trans = translate_lemmas_fast_path(
                                chunk,
                                source=lang,
                                target=target_lang,
                                config=self.config,
                                resolved_paths=self.resolved_paths,
                                provider=provider_to_use,
                            )
                            translated_map.update(reword.fast_provider_results(chunk, chunk_trans))
                            chunk_provenance = getattr(chunk_trans, 'provenance', None) or f'live:{provider_to_use}'
                            translated_provenances.update({lemma: chunk_provenance for lemma in chunk})

                        if translated_map:
                            changes = {}
                            for r_idx, key in zip(selection.rows, selection.keys):
                                lemma = data_rows[r_idx][col_lemma].strip() if col_lemma != -1 and len(data_rows[r_idx]) > col_lemma else ''
                                if not lemma or lemma not in translated_map:
                                    continue
                                changes[key] = {role_fields['word_translation']: translated_map[lemma],
                                                'word_provenance': translated_provenances[lemma]}
                                new_reword_provs[r_idx] = translated_provenances[lemma]
                                new_reword_provs[str(r_idx)] = translated_provenances[lemma]
                                existing_row_provs[r_idx] = translated_provenances[lemma]
                                existing_row_provs[str(r_idx)] = translated_provenances[lemma]
                            if is_sqlite:
                                surviving_ids: List[int] = []
                                commit_reword_sqlite(
                                    storage_adapter, session_zid, changes, selection,
                                    role_fields, data_rows, headers, source_text, self.config, req_zid,
                                    expected_owners=expected_owners, surviving_ids_out=surviving_ids,
                                )
                                if expected_owners and not surviving_ids:
                                    self._publish_revision_guarded_cache(
                                        storage_adapter, session_zid, base_rev, headers, data_rows,
                                        _session_fingerprint(storage_adapter, session_zid, data_rows, headers, role_fields),
                                        role_fields,
                                    )
                                    raise StructuredError(
                                        ErrorCode.ROW_STALE,
                                        "Re-word target owner changed while translation was in progress",
                                    )
                            else:
                                commit_reword_tsv(tsv_path, changes, role_fields)
                            _, output_headers, output_rows = storage_adapter.load_tsv_rows(tsv_path)
                            headers, data_rows, surviving_rows, surviving_keys = self._reconcile_post_commit_reword_rows(
                                data_rows, headers, output_rows, output_headers, role_fields, selection, is_sqlite,
                            )
                            if is_sqlite and expected_owners:
                                surviving_id_set = set(surviving_ids)
                                surviving_rows = [
                                    r_i for r_i in surviving_rows
                                    if expected_owners.get(surviving_keys[r_i], {}).get("id") in surviving_id_set
                                ]
                                surviving_keys = {r_i: surviving_keys[r_i] for r_i in surviving_rows}
                            col_lemma = self._reword_lemma_col(headers, role_fields)
                            selected_row_indices = set(surviving_rows)
                            selected_keys = surviving_keys
                            affected_count = len(surviving_rows)

                            if is_master_overview:
                                prop_lemmas = {
                                    data_rows[r_i][col_lemma].strip()
                                    for r_i in surviving_rows
                                    if col_lemma != -1 and r_i < len(data_rows) and len(data_rows[r_i]) > col_lemma
                                } if is_sqlite else set(translated_map.keys())
                                filtered_tmap = {k: v for k, v in translated_map.items() if k in prop_lemmas}
                                if filtered_tmap:
                                    self.propagate_translations_to_siblings(filtered_tmap, exclude_session_zid=session_zid,
                                        language=lang, lemma_provenances=translated_provenances)
                except StructuredError:
                    raise
                except Exception as e:
                    base_dir = self.resolved_paths.get('base_dir') if isinstance(self.resolved_paths, dict) else None
                    raise _reword_failure(e, self.config, data_rows, source_text, req_zid + ':reword', base_dir=base_dir) from e

        # Re-evaluate dictionary classifications if enabled
        class_cols: List[Tuple[str, int]] = []
        if selected_row_indices and provider != 'none':
            try:
                desk_classification_enabled = self.config.getboolean(SEC_CLASSIFICATION, 'enabled', fallback=True) if self.config and self.config.has_section(SEC_CLASSIFICATION) else True
                kardenwort_workspace = self.resolved_paths.get('kardenwort_workspace')
                if kardenwort_workspace:
                    kardenwort_workspace = Path(kardenwort_workspace)
                    kw_config = load_kardenwort_config(kardenwort_workspace)
                    if desk_classification_enabled and kw_config and kw_config.has_section(SEC_CLASSIFICATION) and kw_config.getboolean(SEC_CLASSIFICATION, 'enabled', fallback=False):
                        classifications = load_classification_dictionaries_for_language(kw_config, kardenwort_workspace, lang)
                        if classifications and col_lemma != -1:
                            class_updates = []
                            for name, c_dict in classifications.items():
                                if name in role_fields and role_fields[name] in headers:
                                    col_idx = headers.index(role_fields[name])
                                    if (name, col_idx) not in class_cols:
                                        class_cols.append((name, col_idx))
                                    for r_idx in selected_row_indices:
                                        if r_idx < len(data_rows):
                                            row = data_rows[r_idx]
                                            sent_val, t_ord_val = selected_keys[r_idx][0], selected_keys[r_idx][1]
                                            lemma_val = row[col_lemma].strip()
                                            val = c_dict.get(lemma_val, "")
                                            while len(row) <= col_idx:
                                                row.append("")
                                            row[col_idx] = val
                                            upd_entry = {
                                                "token_order": t_ord_val,
                                                "sentence_index": sent_val,
                                                "target_lemma": lemma_val,
                                                "field": role_fields[name],
                                                "value": val,
                                            }
                                            if is_sqlite and selected_keys[r_idx] in expected_owners:
                                                upd_entry["id"] = expected_owners[selected_keys[r_idx]]["id"]
                                            class_updates.append(upd_entry)

                            if is_sqlite:
                                if class_updates:
                                    storage_adapter.batch_update_words(session_zid=session_zid, updates_list=class_updates, zid=req_zid)
                            else:
                                comments, headers, data_rows = self._merge_reword_classification_tsv_locked(
                                    storage_adapter, session_zid, tsv_path, class_updates, role_fields,
                                )
                                col_lemma = self._reword_lemma_col(headers, role_fields)
            except Exception as e_class:
                logger.error(f"Failed to update classification fields during reword: {e_class}")

        new_fp = _session_fingerprint(storage_adapter, session_zid, data_rows, headers, role_fields)
        if is_sqlite:
            pre_occ_keys = reword.row_keys(
                data_rows, headers, role_fields.get('sentence_index', 'SentenceSourceIndex'),
                lemma_field=role_fields.get('lemma'),
            )
            pre_occ_provs = reword_query_provenances(storage_adapter, session_zid)
            pre_cache_provs: Optional[Dict[Any, Any]] = {
                index: (
                    pre_occ_provs.get(tuple(map(str, key)))
                    or pre_occ_provs.get((str(key[0]), str(key[1])), '')
                )
                for index, key in enumerate(pre_occ_keys)
            }
        else:
            pre_cache_provs = new_reword_provs or None

        if progressive_automatic and not self._can_publish_progressive_reword(
            storage_adapter, is_sqlite, eff_progressive_queue, session_zid, progressive_generation,
        ):
            return {"status": "superseded", "session_zid": session_zid}

        if not self._cache_reword_session_state(
            session_zid, data_rows, headers, new_fp, pre_cache_provs,
            progressive_automatic, eff_progressive_queue, progressive_generation,
            base_rev=base_rev, storage_adapter=storage_adapter,
            tsv_path=None if is_sqlite else tsv_path, role_fields=role_fields,
            merge_provenances=(not is_sqlite),
        ):
            if progressive_automatic:
                return {"status": "superseded", "session_zid": session_zid}
            raise StructuredError(ErrorCode.NOT_FOUND, f"Session {session_zid} was deleted during reword")
        with self._lock:
            cached_reword = self.sessions.get(session_zid)
            if cached_reword is not None:
                data_rows = [list(r) for r in cached_reword.get("data_rows", data_rows)]
                headers = list(cached_reword.get("headers", headers))
                new_fp = cached_reword.get("fingerprint", new_fp)
                existing_row_provs = dict(cached_reword.get("row_provenances", existing_row_provs))

        occ_keys = reword.row_keys(
            data_rows, headers, role_fields.get('sentence_index', 'SentenceSourceIndex'),
            lemma_field=role_fields.get('lemma'),
        )
        if is_sqlite:
            occurrence_provenances = reword_query_provenances(storage_adapter, session_zid)
            existing_row_provs = {
                index: (
                    occurrence_provenances.get(tuple(map(str, key)))
                    or occurrence_provenances.get((str(key[0]), str(key[1])), '')
                )
                for index, key in enumerate(occ_keys)
            }
        else:
            occurrence_provenances = {
                tuple(map(str, key)): existing_row_provs.get(index, existing_row_provs.get(str(index), ''))
                for index, key in enumerate(occ_keys)
            }

        row_occurrences = reword_query_occurrences(storage_adapter, session_zid)
        with committed_delivery(session_zid, new_fp):
            safe_write_update_js(
                tsv_path,
                data_rows,
                headers,
                role_fields,
                stage="finished",
                status="success",
                zid=session_zid,
                config=self.config, resolved_paths=self.resolved_paths, storage_adapter=storage_adapter,
                class_cols=class_cols if class_cols else None,
                row_provenances=existing_row_provs,
                row_occurrences=row_occurrences,
                occurrence_provenances=occurrence_provenances,
                emit_controller=False,
            )

            structured_rows = format_update_rows_dict(
                data_rows,
                headers,
                role_fields,
                class_cols=class_cols if class_cols else None,
                row_provenances=existing_row_provs,
                row_occurrences=row_occurrences,
                occurrence_provenances=occurrence_provenances,
            )

            self.emit_event(session_zid, {
                "type": "update",
                "stage": "enrichment",
                "status": "success",
                "fingerprint": new_fp,
                "rows": structured_rows,
                "row_provenances": existing_row_provs,
                "rowProvenances": existing_row_provs,
            })

        return {
            "status": "success",
            "session_zid": session_zid,
            "trace_id": req_zid + ":reword",
            "affected_count": affected_count,
            "fingerprint": new_fp,
            "data_rows": data_rows,
            "rows": structured_rows,
            "row_provenances": existing_row_provs,
            "rowProvenances": existing_row_provs,
        }

    def enqueue_progressive_translation(
        self,
        session_zid: str,
        language: str = "en",
        target_lang: str = "ru",
        text_mode: str = "single",
        prompt_name: str = "",
        skip_intellifiller: bool = False,
        zid: Optional[str] = None,
        trace_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        session_zid = _validate_http_session_zid(session_zid, field_name="session_zid")
        safe_lang = _validate_optional_http_language(language) or "en"
        safe_target = _validate_optional_http_language(target_lang, field_name="target_lang") or "ru"
        safe_zid = _validate_optional_http_zid(zid)
        safe_trace = _validate_optional_http_trace_id(trace_id)
        return self.enrichment_queue.enqueue_progressive_task(
            session_zid=session_zid,
            arbiter=self,
            language=safe_lang,
            target_lang=safe_target,
            text_mode=text_mode,
            prompt_name=prompt_name,
            skip_intellifiller=skip_intellifiller,
            zid=safe_zid,
            trace_id=safe_trace,
        )

    def propagate_translations_to_siblings(
        self,
        lemma_translations: Dict[str, str],
        exclude_session_zid: Optional[str] = None,
        language: str = "en",
        lemma_provenances: Optional[Dict[str, str]] = None,
    ):
        """
        Propagates newly translated lemmas simultaneously to all active sibling sessions and their subscribers.
        """
        if not lemma_translations:
            return

        storage_adapter = getattr(self, 'storage_adapter', None) or get_storage_adapter(self.config, self.resolved_paths)
        is_sqlite = (getattr(storage_adapter, 'backend_name', '') == 'sqlite')
        results_dir = resolve_results_dir(self.resolved_paths, self.config)

        with self._lock:
            sibling_zids = [z for z in self.sessions.keys() if z != exclude_session_zid]

        for sib_zid in sibling_zids:
            with self._lock:
                sess = self.sessions.get(sib_zid)
                if not sess:
                    continue
                sess_lang = sess.get("language") or language
                if sess_lang != language:
                    continue
                base_rev = self._session_revisions.get(sib_zid, 0)
                data_rows = [list(r) for r in sess.get("data_rows", [])]
                headers = list(sess.get("headers", []))
                role_fields = dict(sess.get("role_fields", {}))
                row_provenances = dict(sess.get('row_provenances', {}))

            if not data_rows or not headers:
                continue

            col_lemma = headers.index(role_fields['lemma']) if 'lemma' in role_fields and role_fields['lemma'] in headers else (headers.index('WordSource') if 'WordSource' in headers else -1)
            col_word_dest = headers.index(role_fields['word_translation']) if 'word_translation' in role_fields and role_fields['word_translation'] in headers else (headers.index('WordDestination') if 'WordDestination' in headers else -1)

            if col_lemma == -1 or col_word_dest == -1:
                continue

            stored_session = storage_adapter.db.get_session(sib_zid, include_deleted=True) if is_sqlite else None
            if is_sqlite and stored_session is not None and stored_session.get("deleted_at") is not None:
                self.evict_session_cache(sib_zid)
                continue
            keys = reword.row_keys(
                data_rows, headers, role_fields.get('sentence_index', 'SentenceSourceIndex'),
                lemma_field=role_fields.get('lemma'),
            ) if stored_session else None
            modified = False
            updates = []
            added_provs: Dict[Any, Any] = {}
            for row_idx, row in enumerate(data_rows):
                if len(row) <= col_lemma:
                    continue
                lemma_val = row[col_lemma].strip()
                if lemma_val in lemma_translations:
                    trans_val = lemma_translations[lemma_val]
                    if trans_val and not is_unfinished_translation(trans_val):
                        while len(row) <= col_word_dest:
                            row.append("")
                        if is_unfinished_translation(row[col_word_dest]):
                            row[col_word_dest] = trans_val
                            modified = True
                            provenance = (lemma_provenances or {}).get(lemma_val)
                            if provenance:
                                added_provs[row_idx] = provenance
                                added_provs[str(row_idx)] = provenance
                                row_provenances[row_idx] = provenance
                                row_provenances[str(row_idx)] = provenance
                            if keys is not None:
                                updates.append(dict(
                                    sentence_index=keys[row_idx][0], token_order=keys[row_idx][1],
                                    target_lemma=lemma_val, field='word_destination', value=trans_val,
                                ))
                                if provenance:
                                    updates.append(dict(
                                        sentence_index=keys[row_idx][0], token_order=keys[row_idx][1],
                                        target_lemma=lemma_val, field='word_provenance', value=provenance,
                                    ))

            if modified:
                sib_tsv = None
                if is_sqlite:
                    if updates:
                        try:
                            storage_adapter.batch_update_words(session_zid=sib_zid, updates_list=updates, zid=sib_zid)
                        except (StructuredError, QuerySecurityError) as exc:
                            if getattr(exc, "error_code", None) in (ErrorCode.ROW_STALE, "ROW_STALE"):
                                self.evict_session_cache(sib_zid)
                                logger.debug("Skipping trashed sibling %s during translation propagation", sib_zid)
                                continue
                            raise
                else:
                    sib_tsv = find_working_tsv(results_dir, sib_zid, sess_lang, storage_adapter=storage_adapter)
                    if sib_tsv:
                        headers, data_rows, disk_provs, _ = self._merge_translations_tsv_locked(
                            storage_adapter, sib_zid, sib_tsv, lemma_translations, lemma_provenances, role_fields,
                        )
                        added_provs = dict(disk_provs)
                        row_provenances.update(disk_provs)

                new_fp = _session_fingerprint(storage_adapter, sib_zid, data_rows, headers, role_fields)
                pub = self._publish_revision_guarded_cache(
                    storage_adapter, sib_zid, base_rev, headers, data_rows, new_fp, role_fields,
                    tsv_path=sib_tsv, row_provenances=added_provs or None, merge_provenances=True,
                )
                if pub.deleted:
                    continue
                headers, data_rows, new_fp, row_provenances = pub.headers, pub.rows, pub.fingerprint, pub.row_provenances

                sorted_rows = sort_session_data_rows(data_rows, headers, sess_lang, self.config, self.resolved_paths, role_fields=role_fields)
                sentence_field = role_fields.get('sentence_index', 'SentenceSourceIndex')
                occurrence_provenances = reword.project_provenances(data_rows, headers, row_provenances,
                    sentence_field, lemma_field=role_fields.get('lemma')) if 'TokenOrder' in headers and sentence_field in headers else None
                structured_rows = format_update_rows_dict(sorted_rows, headers, role_fields,
                    row_provenances=row_provenances, occurrence_provenances=occurrence_provenances)
                if not is_sqlite and sib_tsv:
                    safe_write_update_js(sib_tsv, sorted_rows, headers, role_fields, stage="translated", zid=sib_zid,
                        config=self.config, resolved_paths=self.resolved_paths, storage_adapter=storage_adapter, row_provenances=row_provenances, occurrence_provenances=occurrence_provenances, emit_controller=False)
                self.emit_event(sib_zid, {
                    "type": "update",
                    "stage": "translated",
                    "status": "success",
                    "fingerprint": new_fp,
                    "rows": structured_rows,
                })

    def _prepare_sqlite_retry_text(self, records, language, target, provider, req_zid, trace_id):
        from kardenwort_alignment import sentence_sources, align_retry_sentences
        source = sentence_sources(records)
        raw = translate_source_text(source, language, target, 'multi', self.config,
            self.resolved_paths, provider, zid=req_zid, trace_id=trace_id)
        main, padded = align_retry_sentences(raw, records)
        provenance = getattr(raw, 'provenance', None) or f'live:{provider}'
        html = format_translated_html(raw, text_mode='multi', text=source, config=self.config)
        return (main, padded, provenance), html

    @staticmethod
    def _filter_verified_sqlite_retry_updates(words, updates):
        words_by_id = {
            int(w['id']): w
            for w in words
            if isinstance(w, dict) and type(w.get('id')) is int and w['id'] >= 1
        }
        verified = []
        committed_rows = []
        committed_lemmas = set()
        stale_skipped = 0
        for item in updates:
            wid = item.get('id')
            if wid is not None:
                cur = words_by_id.get(wid)
                cur_dest = '' if (cur is None or cur.get('word_destination') is None) else str(cur.get('word_destination'))
                owner_ok = (
                    cur is not None
                    and (int(cur['sentence_index']), int(cur['token_order'])) == (item['sentence_index'], item['token_order'])
                    and bundle_contracts.normalize_lemma_key(cur.get('lemma')) == item['expected_lemma']
                    and cur_dest == item['expected_dest']
                )
                if not owner_ok:
                    stale_skipped += 1
                    continue
                verified.append({
                    'id': wid,
                    'sentence_index': item['sentence_index'],
                    'token_order': item['token_order'],
                    'updates': item['updates'],
                })
            else:
                verified.append(item)
            if 'row_idx' in item:
                committed_rows.append(item['row_idx'])
            if item.get('target_lemma'):
                committed_lemmas.add(item['target_lemma'])
        return verified, committed_rows, committed_lemmas, stale_skipped

    @classmethod
    def _resolve_sqlite_retry_updates_in_tx(cls, conn, session_zid, updates):
        if not updates:
            return [], [], set(), 0
        if not any(u.get('id') is not None for u in updates):
            rows_idx = [u['row_idx'] for u in updates if 'row_idx' in u]
            lemmas = {u['target_lemma'] for u in updates if u.get('target_lemma')}
            return updates, rows_idx, lemmas, 0
        cur_words = [
            dict(row) for row in conn.execute(
                'SELECT id, sentence_index, token_order, lemma, word_destination FROM words WHERE session_zid = ?',
                (session_zid,),
            ).fetchall()
        ]
        return cls._filter_verified_sqlite_retry_updates(cur_words, updates)

    @classmethod
    def _commit_sqlite_retry(cls, adapter, session_zid, updates, text_plan, req_zid):
        if not updates and not text_plan:
            return [], set(), 0
        with adapter.db.transaction(zid=req_zid) as conn:
            verified, committed_rows, committed_lemmas, stale_skipped = cls._resolve_sqlite_retry_updates_in_tx(
                conn, session_zid, updates
            )
            if verified:
                adapter.db.batch_update_words(session_zid, verified, zid=req_zid, connection=conn)
            if text_plan:
                main, padded, provenance = text_plan
                adapter.persist_retext(session_zid, main, padded, provenance, req_zid, connection=conn)
        return committed_rows, committed_lemmas, stale_skipped

    def _merge_retry_sentences_tsv_locked(
        self, storage_adapter, session_zid: str, tsv_path, source_raw_text: str, text_mode: str,
        sentence_translations_raw: Any, role_fields: Dict[str, str],
    ):
        from kardenwort_alignment import resolve_destination_columns
        with self._session_io_gate(session_zid), storage_adapter.file_lock(tsv_path):
            comments, disk_headers, disk_rows = storage_adapter.load_tsv_rows(tsv_path)
            dest_col, dest2_col = resolve_destination_columns(disk_headers, role_fields)
            col_sent_dest = -1 if dest_col is None else dest_col
            col_sent_dest2 = -1 if dest2_col is None else dest2_col
            col_sent_idx = self._resolve_role_col(disk_headers, role_fields, 'sentence_index', 'SentenceSourceIndex')
            resolve_translations(
                source_raw_text, text_mode, disk_rows, col_sent_idx, col_sent_dest,
                sentence_translations_raw, tsv_path, comments, disk_headers,
                col_sentence_dest2=col_sent_dest2, persist=False, return_single=False,
            )
            storage_adapter.save_tsv_rows_safely(tsv_path, comments, disk_headers, disk_rows)
            return comments, disk_headers, disk_rows

    @operation_preferences
    def retry_session_rows(
        self,
        session_zid: str,
        row_ids: Optional[List[int]] = None,
        language: Optional[str] = None,
        target_lang: Optional[str] = None,
        zid: Optional[str] = None,
        trace_id: Optional[str] = None,
        token_orders: Optional[List[Any]] = None,
        target_coordinates=None,
    ) -> Dict[str, Any]:
        session_zid = _validate_http_session_zid(session_zid, field_name="session_zid")
        language = _validate_optional_http_language(language)
        target_lang = _validate_optional_http_language(target_lang, field_name="target_lang")
        trace_id = _validate_optional_http_trace_id(trace_id)
        try:
            reword.validate_session_targets(session_zid, target_coordinates)
        except ValueError as exc:
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, str(exc)) from exc
        req_zid = _validate_optional_http_zid(zid) or generate_unique_zid()
        eff_trace_id = trace_id or f"{session_zid}:retry"
        lang = language or self.config.get(SEC_SETTINGS, 'default_language', fallback='en')
        target_l = target_lang or self.config.get(SEC_SETTINGS, 'default_target_language', fallback='ru')

        storage_adapter = getattr(self, 'storage_adapter', None) or get_storage_adapter(self.config, self.resolved_paths)
        is_sqlite = (getattr(storage_adapter, 'backend_name', '') == 'sqlite')

        tsv_path = session_zid if is_sqlite else None
        with self._lock:
            if session_zid in self.sessions:
                sess = self.sessions[session_zid]
                if sess.get("language"):
                    lang = sess["language"]
                if sess.get("target_lang"):
                    target_l = sess["target_lang"]
                if not is_sqlite and sess.get("tsv_path"):
                    cand = Path(sess["tsv_path"])
                    if cand.exists():
                        tsv_path = cand

        results_dir = resolve_results_dir(self.resolved_paths, self.config)
        if not tsv_path:
            tsv_path = find_working_tsv(
                results_dir, session_zid, lang, storage_adapter=storage_adapter, allow_direct_path=False
            )
            if not tsv_path:
                tsv_path = results_dir / f"{session_zid}.{lang}.tsv"

        if not is_sqlite and (not tsv_path or not tsv_path.exists()):
            raise StructuredError(ErrorCode.NOT_FOUND, f"Working session {session_zid} not found")

        comments, headers, data_rows = [], [], []
        with storage_adapter.file_lock(tsv_path):
            comments, headers, data_rows = storage_adapter.load_tsv_rows(tsv_path)

        mapping = _load_controller_mapping(self.resolved_paths['anki_mapping_file'])
        role_fields = get_role_fields(mapping, headers)
        col_lemma = headers.index(role_fields['lemma']) if 'lemma' in role_fields and role_fields['lemma'] in headers else (headers.index('WordSource') if 'WordSource' in headers else -1)
        col_word_dest = headers.index(role_fields['word_translation']) if 'word_translation' in role_fields and role_fields['word_translation'] in headers else (headers.index('WordDestination') if 'WordDestination' in headers else -1)
        col_token_order = headers.index("TokenOrder") if "TokenOrder" in headers else -1

        # If session is active in-memory, preserve its coherent headers/data_rows order; otherwise sort initial load
        with self._lock:
            base_rev = self._session_revisions.get(session_zid, 0)
            warm_sess = self.sessions.get(session_zid)
            warm_headers = list(warm_sess["headers"]) if (warm_sess and warm_sess.get("headers")) else []
            warm_manifest_ok = (not is_sqlite) or ('TokenOrder' in warm_headers or 'token_order' in warm_headers)
            if warm_sess and warm_sess.get("data_rows") and warm_manifest_ok:
                data_rows = [list(r) for r in warm_sess["data_rows"]]
                if warm_headers:
                    headers = warm_headers
                    role_fields = get_role_fields(mapping, headers)
                    col_lemma = headers.index(role_fields['lemma']) if 'lemma' in role_fields and role_fields['lemma'] in headers else (headers.index('WordSource') if 'WordSource' in headers else -1)
                    col_word_dest = headers.index(role_fields['word_translation']) if 'word_translation' in role_fields and role_fields['word_translation'] in headers else (headers.index('WordDestination') if 'WordDestination' in headers else -1)
                    col_token_order = headers.index("TokenOrder") if "TokenOrder" in headers else -1
            else:
                data_rows = sort_session_data_rows(data_rows, headers, lang, self.config, self.resolved_paths, role_fields=role_fields)

        if col_lemma == -1:
            raise StructuredError(ErrorCode.DESK_FAILED, f"Lemma column not found for session {session_zid}")

        retry_owners: Dict[Any, Dict[str, Any]] = {}
        if is_sqlite:
            restored, data_rows, headers, role_fields, row_word_ids = self._align_sqlite_reword_state(
                storage_adapter, session_zid, data_rows, headers, role_fields, mapping, lang,
            )
            col_lemma = headers.index(role_fields['lemma']) if 'lemma' in role_fields and role_fields['lemma'] in headers else (headers.index('WordSource') if 'WordSource' in headers else -1)
            col_word_dest = headers.index(role_fields['word_translation']) if 'word_translation' in role_fields and role_fields['word_translation'] in headers else (headers.index('WordDestination') if 'WordDestination' in headers else -1)
            col_token_order = headers.index("TokenOrder") if "TokenOrder" in headers else -1
            source = restored.get('source_text', '')
            selected = row_ids
            if row_ids is None and token_orders is None and target_coordinates is None:
                selected = [index for index, row in enumerate(data_rows)
                            if col_word_dest == -1 or is_unfinished_translation(
                                row[col_word_dest] if len(row) > col_word_dest else ''
                            )]
            try:
                selection = resolve_reword_request(data_rows, headers, role_fields, source, self.config,
                    targets=target_coordinates, selected_rows=selected, token_orders=token_orders,
                    row_word_ids=row_word_ids)
            except ValueError as exc:
                raise StructuredError(ErrorCode.INVALID_PAYLOAD, str(exc)) from exc
            target_indices = list(selection.rows)
            selected_keys = dict(zip(selection.rows, selection.keys))
            retry_owners = capture_sqlite_reword_owners(selection, restored.get('words') or [])
        else:
            if target_coordinates is not None:
                try:
                    reword._validate_target_word_ids_absent(reword.descriptors(target_coordinates))
                except reword.InvalidRewordTarget as exc:
                    raise StructuredError(ErrorCode.INVALID_PAYLOAD, str(exc)) from exc
            target_indices = []
            if token_orders is not None:
                token_orders_set = {str(to).strip() for to in token_orders if to is not None and str(to).strip() != ""}
                for idx, r in enumerate(data_rows):
                    t_ord = str(r[col_token_order]).strip() if col_token_order != -1 and len(r) > col_token_order else str(idx)
                    if t_ord in token_orders_set:
                        target_indices.append(idx)
            elif row_ids is not None:
                for r in row_ids:
                    r_text = str(r)
                    if not isinstance(r, bool) and r_text.isascii() and r_text.isdigit() and 0 <= int(r_text) < len(data_rows):
                        target_indices.append(int(r_text))
                    else:
                        r_str = str(r).strip()
                        for idx, row in enumerate(data_rows):
                            t_ord = str(row[col_token_order]).strip() if col_token_order != -1 and len(row) > col_token_order else str(idx)
                            if t_ord == r_str:
                                target_indices.append(idx)
            elif target_coordinates is not None:
                target_indices = []
            else:
                for idx, r in enumerate(data_rows):
                    if len(r) > col_lemma and r[col_lemma].strip():
                        dest_val = r[col_word_dest].strip() if col_word_dest != -1 and len(r) > col_word_dest else ""
                        if is_unfinished_translation(dest_val):
                            target_indices.append(idx)

            target_indices = list(dict.fromkeys(target_indices))

        lemmas_to_retry = []
        seen = set()
        for idx in target_indices:
            row = data_rows[idx]
            if len(row) > col_lemma and row[col_lemma].strip():
                l_val = row[col_lemma].strip()
                if l_val not in seen:
                    seen.add(l_val)
                    lemmas_to_retry.append(l_val)

        translated_map = {}
        fast_prov = None
        if lemmas_to_retry:
            lemma_chain, _ = resolve_provider_chain(self.config, task_type='lemma') if self.config else (['google'], 'chain')
            provider = lemma_chain[0] if lemma_chain else 'google'
            try:
                translated_map = translate_lemmas_fast_path(
                    lemmas_to_retry,
                    lang,
                    target_l,
                    self.config,
                    self.resolved_paths,
                    provider,
                )
                reword.fast_provider_results(lemmas_to_retry, translated_map)
                fast_prov = getattr(translated_map, 'provenance', None) or f"live:{provider}"
            except Exception as e:
                logger.error(f"Retry translation failed: {e}")
                raise StructuredError(ErrorCode.DESK_FAILED, f"Retry translation failed: {e}") from e

        updates = []
        if translated_map:
            if col_word_dest == -1:
                headers.append(role_fields.get('word_translation', 'WordDestination'))
                col_word_dest = len(headers) - 1
                for r in data_rows:
                    r.append("")

            for row_idx in target_indices:
                row = data_rows[row_idx]
                if len(row) > col_lemma:
                    l_val = row[col_lemma].strip()
                    if l_val in translated_map:
                        t_val = translated_map[l_val]
                        if t_val and str(t_val).strip():
                            while len(row) <= col_word_dest:
                                row.append("")
                            row[col_word_dest] = t_val
                            if is_sqlite:
                                owner_snap = retry_owners.get(selected_keys[row_idx])
                                upd_item: Dict[str, Any] = dict(
                                    sentence_index=selected_keys[row_idx][0],
                                    token_order=selected_keys[row_idx][1],
                                    target_lemma=l_val,
                                    row_idx=row_idx,
                                    updates=dict(word_destination=t_val, word_provenance=fast_prov),
                                )
                                if owner_snap is not None:
                                    upd_item["id"] = owner_snap["id"]
                                    upd_item["expected_lemma"] = owner_snap["lemma_key"]
                                    upd_item["expected_dest"] = owner_snap["fields"]["word_destination"]
                                updates.append(upd_item)

            if not is_sqlite:
                comments, headers, data_rows = self._merge_retry_tsv_locked(
                    storage_adapter, session_zid, tsv_path, target_indices, translated_map, role_fields,
                )
                sib_provs = {lemma: fast_prov for lemma in translated_map} if fast_prov else None
                self.propagate_translations_to_siblings(
                    translated_map, exclude_session_zid=session_zid, language=lang, lemma_provenances=sib_provs,
                )

        translated_text_res = None
        retry_text_plan = None
        need_sentence_trans = False
        text_provider = None
        if row_ids is None and token_orders is None and target_coordinates is None:
            from kardenwort_alignment import resolve_destination_columns
            dest_col, _ = resolve_destination_columns(headers, role_fields)
            col_sentence_dest = -1 if dest_col is None else dest_col

            source_raw_text = ""
            text_mode = 'single'
            if is_sqlite:
                from kardenwort_alignment import unresolved_sentences
                retry_records = unresolved_sentences(self._read_retext_sentences(storage_adapter, session_zid))
                restored = storage_adapter.restore_session(session_zid)
                source_raw_text = restored.get("source_raw_text") or restored.get("source_text", "")
                text_mode = restored.get("text_mode") or 'single'
            else:
                txt_cand = tsv_path.with_suffix('.txt') if tsv_path else None
                if txt_cand and txt_cand.exists():
                    source_raw_text = txt_cand.read_text(encoding='utf-8')

            need_sentence_trans = False
            if is_sqlite:
                need_sentence_trans = bool(retry_records)
            elif source_raw_text and col_sentence_dest != -1:
                if not any(len(r) > col_sentence_dest and r[col_sentence_dest].strip() for r in data_rows):
                    need_sentence_trans = True

            if need_sentence_trans and source_raw_text:
                text_chain, _ = resolve_provider_chain(self.config, task_type='text') if self.config else (['google'], 'chain')
                text_provider = text_chain[0] if text_chain else 'google'
                try:
                    if is_sqlite:
                        from kardenwort_alignment import patch_translation_rows
                        retry_text_plan, translated_text_res = self._prepare_sqlite_retry_text(
                            retry_records, lang, target_l, text_provider, req_zid, eff_trace_id)
                        data_rows = patch_translation_rows(data_rows, headers, role_fields,
                            retry_text_plan[0], retry_text_plan[1])
                    else:
                        sentence_translations_raw = translate_source_text(
                            source_raw_text, lang, target_l, text_mode, self.config, self.resolved_paths, text_provider, zid=req_zid, trace_id=eff_trace_id)
                        comments, headers, data_rows = self._merge_retry_sentences_tsv_locked(
                            storage_adapter, session_zid, tsv_path, source_raw_text, text_mode,
                            sentence_translations_raw, role_fields,
                        )
                        translated_text_res = format_translated_html(sentence_translations_raw, text_mode=text_mode, text=source_raw_text, config=self.config)
                except Exception as text_err:
                    if is_sqlite:
                        raise StructuredError(ErrorCode.DESK_FAILED, f'Sentence translation retry failed: {text_err}') from text_err
                    logger.warning(f"Sentence translation retry failed: {text_err}")

        committed_retry_indices = list(target_indices)
        committed_retry_lemmas = set(translated_map.keys())
        stale_retry_skipped = 0
        if is_sqlite:
            committed_retry_indices, committed_retry_lemmas, stale_retry_skipped = self._commit_sqlite_retry(
                storage_adapter, session_zid, updates, retry_text_plan, req_zid
            )

        fresh_restored = None
        if is_sqlite and (updates or retry_text_plan):
            headers, data_rows, fresh_restored = self._refresh_sqlite_restored_rows(
                storage_adapter, session_zid, headers, data_rows,
            )
            col_token_order = headers.index("TokenOrder") if "TokenOrder" in headers else -1

        if is_sqlite and updates and not committed_retry_indices and stale_retry_skipped > 0 and not retry_text_plan:
            reconciled_fp = _session_fingerprint(
                storage_adapter, session_zid, data_rows, headers, role_fields, restored=fresh_restored,
            )
            self._publish_revision_guarded_cache(
                storage_adapter, session_zid, base_rev, headers, data_rows, reconciled_fp, role_fields,
                tsv_path=None, extra_fields={"role_fields": dict(role_fields)},
            )
            raise StructuredError(
                ErrorCode.ROW_STALE,
                "Retry target changed while recovery was in progress",
            )

        effective_target_indices = committed_retry_indices if (is_sqlite and updates) else target_indices
        retried_row_provenances = {}
        if fast_prov:
            allow_alias = progressive._row_token_aliases_safe(data_rows, col_token_order)
            for row_idx in effective_target_indices:
                if 0 <= row_idx < len(data_rows):
                    progressive._record_row_provenance(
                        data_rows[row_idx], row_idx, col_token_order, fast_prov,
                        retried_row_provenances, allow_token_alias=allow_alias,
                    )

        effective_text_prov = retry_text_plan[2] if retry_text_plan else (f"live:{text_provider}" if (need_sentence_trans and translated_text_res) else None)
        refreshed_sentences = None
        if is_sqlite and retry_text_plan:
            refreshed_sentences = progressive.sentence_summary_rows(
                storage_adapter.db.get_sentences_by_session(session_zid)
            )

        new_fp = _session_fingerprint(
            storage_adapter, session_zid, data_rows, headers, role_fields, restored=fresh_restored,
        )
        committed_translated_map = (
            {k: v for k, v in translated_map.items() if k in committed_retry_lemmas}
            if (is_sqlite and updates)
            else translated_map
        )
        if is_sqlite and committed_translated_map:
            sib_provs = {lemma: fast_prov for lemma in committed_translated_map} if fast_prov else None
            with committed_delivery(session_zid, new_fp):
                self.propagate_translations_to_siblings(
                    committed_translated_map, exclude_session_zid=session_zid, language=lang, lemma_provenances=sib_provs,
                )
        target_indices = effective_target_indices
        retry_extra_fields: Dict[str, Any] = {"role_fields": dict(role_fields)}
        if translated_text_res is not None:
            retry_extra_fields["translated_text"] = translated_text_res
            retry_extra_fields["translatedText"] = translated_text_res
        if effective_text_prov:
            retry_extra_fields["text_provenance"] = effective_text_prov
            retry_extra_fields["textProvenance"] = effective_text_prov
        if refreshed_sentences is not None:
            retry_extra_fields["sentences"] = refreshed_sentences

        pub = self._publish_revision_guarded_cache(
            storage_adapter, session_zid, base_rev, headers, data_rows, new_fp, role_fields,
            tsv_path=None if is_sqlite else tsv_path,
            row_provenances=retried_row_provenances or None,
            merge_provenances=True,
            extra_fields=retry_extra_fields,
        )
        headers, data_rows, new_fp = pub.headers, pub.rows, pub.fingerprint

        with self._lock:
            is_active_session = (session_zid in self.sessions)

        if is_active_session or (row_ids is not None and len(row_ids) > 0) or (token_orders is not None and len(token_orders) > 0):
            display_rows = data_rows
        else:
            display_rows = sort_session_data_rows(data_rows, headers, lang, self.config, self.resolved_paths, role_fields=role_fields)

        structured_rows = format_storage_update_rows(storage_adapter, session_zid, display_rows, headers, role_fields, retried_row_provenances)

        if not is_sqlite and tsv_path:
            safe_write_update_js(tsv_path, display_rows, headers, role_fields, stage="translated", status="success", translated_text=translated_text_res, text_provenance=effective_text_prov, zid=session_zid, trace_id=eff_trace_id, row_provenances=retried_row_provenances, config=self.config, resolved_paths=self.resolved_paths, storage_adapter=storage_adapter, emit_controller=False)

        event_payload = {
            "type": "update",
            "stage": "translated",
            "status": "success",
            "fingerprint": new_fp,
            "rows": structured_rows,
            "retried_rows": target_indices,
            "row_provenances": retried_row_provenances,
            "rowProvenances": retried_row_provenances,
        }
        if translated_text_res is not None:
            event_payload["translated_text"] = translated_text_res
            event_payload["translatedText"] = translated_text_res
        if effective_text_prov:
            event_payload["text_provenance"] = effective_text_prov
            event_payload["textProvenance"] = effective_text_prov
        if retry_text_plan:
            event_payload['sentences'] = retry_text_plan[0]
        with committed_delivery(session_zid, new_fp):
            self.emit_event(session_zid, event_payload)

        res_payload = {
            "status": "success",
            "session_zid": session_zid,
            "fingerprint": new_fp,
            "retried_rows": target_indices,
            "data_rows": data_rows,
            "rows": structured_rows,
            "row_provenances": retried_row_provenances,
            "rowProvenances": retried_row_provenances,
        }
        if translated_text_res is not None:
            res_payload["translated_text"] = translated_text_res
            res_payload["translatedText"] = translated_text_res
        if effective_text_prov:
            res_payload["text_provenance"] = effective_text_prov
            res_payload["textProvenance"] = effective_text_prov
        if retry_text_plan:
            res_payload['sentences'] = retry_text_plan[0]
        return res_payload

    def get_queue_status(self) -> Dict[str, Any]:
        return self.enrichment_queue.get_status()


# ---------------------------------------------------------------------------
# Controller HTTP Request Handler
# ---------------------------------------------------------------------------
def generate_server_zid(server) -> str:
    now = datetime.now()
    if hasattr(server, 'seq_lock') and hasattr(server, 'seq_counter'):
        with server.seq_lock:
            server.seq_counter = (server.seq_counter + 1) % 10000
            seq = server.seq_counter
    else:
        seq = 0
    return f"{now:%Y%m%d%H%M%S}-{seq:04d}"


MAX_IMPORT_TSV_BYTES = 10 * 1024 * 1024


def request_preference_scope(path):
    return path.startswith('/session') or path in (
        '/',
        '/api/v1/render',
        '/render',
        '/lookup',
        '/api/v1/lookup',
        '/verify-language',
        '/api/v1/export',
        '/api/v1/confirm-language',
        '/api/v1/tag',
        '/api/v1/sessions/import-tsv',
        '/api/v1/admin/sessions/import-tsv',
        '/api/v1/admin/projects/export-deck',
        '/api/v1/admin/projects/synthesize',
    )


_ROUTE_ALLOWED_METHODS = ROUTE_ALLOWED_METHODS
_WORKER_STATUS_RE = WORKER_STATUS_RE
_SESSION_TSV_RE = SESSION_TSV_RE
_STRICT_ASCII_INT_RE = re.compile(r"^-?[0-9]+$")
_SSE_TOKEN_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_MAX_SSE_STREAM_SESSIONS = 256


def _validate_sse_id(raw: Any, field_name: str) -> str:
    if not isinstance(raw, str):
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, f"Field '{field_name}' must be a non-empty identifier")
    cleaned = raw.strip()
    if not cleaned or not _SSE_TOKEN_ID_RE.match(cleaned):
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, f"Field '{field_name}' has invalid format")
    return cleaned


def _parse_sse_session_list(raw_values: Any) -> List[str]:
    if not isinstance(raw_values, list):
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Field 'sessions' must be a list of session identifiers")
    if len(raw_values) > _MAX_SSE_STREAM_SESSIONS:
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, f"Too many SSE sessions (max {_MAX_SSE_STREAM_SESSIONS})")
    seen = set()
    result: List[str] = []
    for item in raw_values:
        cleaned = _validate_sse_id(item, "sessions[]")
        if cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _content_disposition_attachment(filename: str) -> str:
    cleaned = re.sub(r'[\r\n"\\]+', '_', str(filename or 'download')).strip() or 'download'
    ascii_safe = cleaned.encode('ascii', 'ignore').decode('ascii').strip()
    ascii_safe = re.sub(r'[^A-Za-z0-9._\- ]+', '_', ascii_safe).strip(' .') or 'download'
    if ascii_safe == cleaned:
        return f'attachment; filename="{ascii_safe}"'
    encoded = urllib.parse.quote(cleaned, safe='')
    return f'attachment; filename="{ascii_safe}"; filename*=UTF-8\'\'{encoded}'


_allowed_methods_for_path = allowed_methods_for_path


def _parse_strict_int(
    value: Any,
    field_name: str,
    *,
    min_value: Optional[int] = None,
    max_value: Optional[int] = None,
    allow_str: bool = False,
) -> int:
    if isinstance(value, bool):
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, f"Field '{field_name}' must be an integer, not boolean")
    if isinstance(value, int):
        parsed = value
    elif allow_str and isinstance(value, str) and value.isascii() and _STRICT_ASCII_INT_RE.match(value.strip()):
        parsed = int(value.strip())
    else:
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, f"Field '{field_name}' must be a valid integer")
    if min_value is not None and parsed < min_value:
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, f"Field '{field_name}' must be >= {min_value}")
    if max_value is not None and parsed > max_value:
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, f"Field '{field_name}' must be <= {max_value}")
    return parsed


def _parse_strict_non_negative_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool):
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, f"Field '{field_name}' must be a number, not boolean")
    try:
        parsed = float(value)
    except (ValueError, TypeError):
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, f"Field '{field_name}' must be a numeric value")
    if not math.isfinite(parsed) or parsed < 0:
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, f"Field '{field_name}' must be a non-negative finite number")
    return parsed


def _parse_strict_bool(value: Any, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, f"Field '{field_name}' must be a boolean")
    return value


_RENDER_RESPONSE_MODES = frozenset(("full", "html_b64", "metadata"))


def _extract_render_response_mode(body: dict, qs: dict) -> Any:
    if isinstance(body, dict):
        for key in ("response_mode", "response-mode"):
            if key in body:
                return body[key]
    if isinstance(qs, dict):
        for key in ("response_mode", "response-mode"):
            values = qs.get(key)
            if values:
                return values[0]
    return None


def _parse_render_response_mode(body: dict, qs: dict) -> str:
    raw_mode = _extract_render_response_mode(body, qs)
    if raw_mode is None:
        return "full"
    if not isinstance(raw_mode, str):
        raise StructuredError(
            ErrorCode.INVALID_PAYLOAD,
            "Field 'response_mode' must be a string ('full', 'html_b64', or 'metadata')",
        )
    normalized = raw_mode.strip().lower()
    if normalized not in _RENDER_RESPONSE_MODES:
        raise StructuredError(
            ErrorCode.INVALID_PAYLOAD,
            f"Invalid response_mode {raw_mode!r}: expected 'full', 'html_b64', or 'metadata'",
        )
    return normalized


def _build_render_response_payload(
    resolved_zid: str,
    html_result: str,
    child_args: Any,
    response_mode: str,
) -> dict:
    payload = {
        "ok": True,
        "zid": resolved_zid,
        "session_zid": resolved_zid,
        "children": child_args or [],
    }
    if response_mode == "metadata":
        return payload
    payload["html_b64"] = encode(html_result)
    if response_mode == "full":
        payload["html"] = html_result
    return payload


_TRUTHY_QUERY_FLAGS = frozenset(("", "1", "true", "yes", "on"))


def _parse_optional_query_flag(qs: dict, name: str, raw_query: str = "") -> Optional[bool]:
    values = qs.get(name) if isinstance(qs, dict) else None
    if not values and raw_query:
        values = urllib.parse.parse_qs(raw_query, keep_blank_values=True).get(name)
    if not values:
        return None
    return str(values[0] or "").strip().lower() in _TRUTHY_QUERY_FLAGS


def _parse_query_flag(qs: dict, name: str, raw_query: str = "") -> bool:
    return bool(_parse_optional_query_flag(qs, name, raw_query))


def _optional_target_lemma(raw_lemma: Any) -> Optional[str]:
    if raw_lemma is None:
        return None
    if not isinstance(raw_lemma, str) or not raw_lemma.strip():
        raise StructuredError(
            ErrorCode.INVALID_PAYLOAD,
            "Field 'occurrence_targets.target_lemma' must be a non-empty string",
        )
    return raw_lemma.strip()


def _parse_tag_occurrence_target(entry: Any) -> Dict[str, Any]:
    if not isinstance(entry, dict):
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Each occurrence target must be a JSON object")
    if entry.get("sentence_idx") is None or entry.get("token_order") is None:
        raise StructuredError(
            ErrorCode.INVALID_PAYLOAD,
            "Each occurrence target requires 'sentence_idx' and 'token_order'",
        )
    target: Dict[str, Any] = {
        "sentence_idx": _parse_strict_int(entry["sentence_idx"], "occurrence_targets.sentence_idx", min_value=1),
        "token_order": _parse_strict_int(entry["token_order"], "occurrence_targets.token_order", min_value=0),
    }
    lemma = _optional_target_lemma(entry.get("target_lemma"))
    if lemma is not None:
        target["target_lemma"] = lemma
    try:
        wid = bundle_contracts.parse_word_id_aliases(entry)
    except bundle_contracts.BundleContractError as exc:
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, exc.message) from exc
    if wid is not None:
        target["word_id"] = wid
    return target


def _parse_tag_occurrence_targets(raw_targets: Any) -> Optional[List[Dict[str, Any]]]:
    if raw_targets is None:
        return None
    if not isinstance(raw_targets, list) or not raw_targets:
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Field 'occurrence_targets' must be a non-empty list")
    targets: List[Dict[str, Any]] = []
    seen = set()
    for entry in raw_targets:
        target = _parse_tag_occurrence_target(entry)
        key = (
            target["sentence_idx"],
            target["token_order"],
            target.get("target_lemma", ""),
            target.get("word_id"),
        )
        if key not in seen:
            seen.add(key)
            targets.append(target)
    return targets


def _build_tag_deltas(
    row_id_val: int,
    token_order_val: int,
    sentence_idx_val: int,
    selected_col: str,
    tag_status: bool,
    occurrence_targets: Optional[List[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    value_str = "1" if tag_status else ""
    if occurrence_targets is None:
        return [{
            "row_id": row_id_val,
            "token_order": token_order_val,
            "sentence_idx": sentence_idx_val,
            "column": selected_col,
            "value": value_str,
        }]
    deltas: List[Dict[str, Any]] = []
    for target in occurrence_targets:
        delta: Dict[str, Any] = {
            "row_id": row_id_val,
            "token_order": target["token_order"],
            "sentence_idx": target["sentence_idx"],
            "column": selected_col,
            "value": value_str,
        }
        if "target_lemma" in target:
            delta["target_lemma"] = target["target_lemma"]
        if "word_id" in target:
            delta["word_id"] = target["word_id"]
        deltas.append(delta)
    return deltas


def _parse_tag_fingerprint_strict(body: Dict[str, Any]) -> str:
    try:
        return bundle_contracts.parse_required_tag_fingerprint(body)
    except bundle_contracts.BundleContractError as exc:
        code = ErrorCode.MISSING_FIELD if exc.error_code == "MISSING_FIELD" else ErrorCode.INVALID_PAYLOAD
        raise StructuredError(code, exc.message) from exc


def _parse_api_tag_request(body: Dict[str, Any]) -> Dict[str, Any]:
    for req_field in ('session_zid', 'language', 'row_id', 'status'):
        if req_field not in body:
            raise StructuredError(ErrorCode.MISSING_FIELD, f"Missing required payload field: '{req_field}'")
    fingerprint_val = _parse_tag_fingerprint_strict(body)
    tag_status = _parse_strict_bool(body["status"], "status")
    row_id_val = _parse_strict_int(body["row_id"], "row_id", min_value=0)
    token_order_val = (
        _parse_strict_int(body["token_order"], "token_order", min_value=0)
        if "token_order" in body and body["token_order"] is not None
        else row_id_val
    )
    occurrence_targets = _parse_tag_occurrence_targets(body.get("occurrence_targets"))
    session_zid_val, lang_val = _parse_tag_identity(body)
    top_sentence_idx = (
        _parse_strict_int(body["sentence_idx"], "sentence_idx", min_value=1)
        if "sentence_idx" in body and body["sentence_idx"] is not None
        else None
    )
    try:
        bundle_contracts.validate_tag_sentence_consistency(top_sentence_idx, occurrence_targets)
    except bundle_contracts.BundleContractError as exc:
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, exc.message) from exc
    return {
        "session_zid": session_zid_val,
        "language": lang_val,
        "fingerprint": fingerprint_val,
        "tag_status": tag_status,
        "row_id": row_id_val,
        "token_order": token_order_val,
        "occurrence_targets": occurrence_targets,
        "top_sentence_idx": top_sentence_idx,
    }


def _sync_request_language(req_cfg, shared_cfg, lang_res):
    if req_cfg is None or req_cfg is shared_cfg:
        return
    snap = getattr(req_cfg, '_sqlite_preferences_snapshot', None)
    if snap is not None:
        updated = {
            'values': dict(snap['values'], default_language=lang_res['language']),
            'revisions': dict(snap['revisions'], default_language=lang_res['revision']),
        }
        project_preferences(req_cfg, updated)
        return
    if not req_cfg.has_section(SEC_SETTINGS):
        req_cfg.add_section(SEC_SETTINGS)
    req_cfg.set(SEC_SETTINGS, 'default_language', lang_res['language'])


def _redact_url_tokens(text: str) -> str:
    return bundle_contracts.redact_url_tokens(text)


def _controller_error_secrets(server: Any) -> Tuple[str, ...]:
    if server is None:
        return ()
    extra = (getattr(server, 'api_key', ''), *getattr(server, 'external_secrets', ()))
    resolved = getattr(server, 'resolved_paths', None)
    base_dir = resolved.get('base_dir') if isinstance(resolved, dict) else None
    return _secrets_store.collect_redaction_secrets(getattr(server, 'config', None), base_dir=base_dir, extra=extra)


def _redact_unhandled_error(text: str, secrets: Tuple[str, ...] = ()) -> str:
    return bundle_contracts.redact_sensitive_text(text, secrets)


def _tokens_match(provided_token: Any, expected_api_key: str) -> bool:
    if not isinstance(provided_token, str):
        return False
    import hmac
    return hmac.compare_digest(
        provided_token.strip().encode('utf-8'),
        expected_api_key.encode('utf-8'),
    )


def _has_query_token_param(raw_path: str, qs: Optional[Dict[str, Any]] = None) -> bool:
    if qs and any(str(k).lower() in ('token', 'api_token') for k in qs):
        return True
    parsed = urllib.parse.urlparse(raw_path or '')
    raw_qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    return any(k.lower() in ('token', 'api_token') for k in raw_qs)


def _redact_structured_details(value: Any, secrets: Tuple[str, ...]) -> Any:
    if isinstance(value, str):
        return _redact_unhandled_error(value, secrets)
    if isinstance(value, dict):
        return {k: _redact_structured_details(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_structured_details(v, secrets) for v in value]
    return value


def _redact_health_db_status(db_status: Any, server: Any) -> Any:
    if not isinstance(db_status, dict):
        return db_status
    cleaned = dict(db_status)
    cleaned.pop("database_path", None)
    if cleaned.get("error") is not None:
        secrets = _controller_error_secrets(server)
        cleaned["error"] = _redact_unhandled_error(str(cleaned["error"]), secrets)
    return cleaned


def _is_expected_sse_disconnect(exc: BaseException) -> bool:
    if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError)):
        return True
    return isinstance(exc, OSError) and getattr(exc, 'winerror', None) == 10038


def _parse_batch_scope(body: Dict[str, Any]) -> BatchScope:
    try:
        return decode_batch_scope(body)
    except AdminContractError as err:
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, err.message) from err


def _validate_http_session_zid(raw: Any, *, field_name: str = "session_zid") -> str:
    try:
        return bundle_contracts.validate_parent_session_zid(raw)
    except bundle_contracts.BundleContractError as exc:
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, f"Invalid '{field_name}': {exc.message}") from exc


def _validate_optional_http_zid(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    return _validate_http_session_zid(raw, field_name="zid")


def _validate_optional_http_language(
    raw: Any,
    *,
    field_name: str = "language",
    allow_empty: bool = True,
) -> Optional[str]:
    try:
        return bundle_contracts.validate_optional_session_language(
            raw, field_name=field_name, allow_empty=allow_empty
        )
    except bundle_contracts.BundleContractError as exc:
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, exc.message) from exc


def _validate_optional_http_trace_id(raw: Any, *, field_name: str = "trace_id") -> Optional[str]:
    try:
        return bundle_contracts.validate_optional_trace_id(raw, field_name=field_name)
    except bundle_contracts.BundleContractError as exc:
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, exc.message) from exc


_WINDOWS_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:(?=[/\\])")


def _has_ascii_control_char(raw: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in raw)


def _has_double_sep_prefix(raw: str) -> bool:
    return len(raw) >= 2 and raw[0] in ("\\", "/") and raw[1] in ("\\", "/")


def _has_unsafe_colon(raw: str) -> bool:
    tail = raw[2:] if _WINDOWS_DRIVE_PREFIX_RE.match(raw) else raw
    return ":" in tail


def _is_windows_drive_relative(raw: str) -> bool:
    return len(raw) >= 2 and raw[0].isalpha() and raw[1] == ":" and (len(raw) == 2 or raw[2] not in ("\\", "/"))


def _has_reserved_dos_segment(raw: str) -> bool:
    tail = raw[2:] if _WINDOWS_DRIVE_PREFIX_RE.match(raw) else raw
    for seg in re.split(r"[/\\]+", tail):
        if seg and bundle_contracts.is_windows_reserved_device_name(seg):
            return True
    return False


def _has_trailing_sep(raw: str) -> bool:
    return bool(raw) and raw[-1] in ("\\", "/")


def _has_unsafe_render_tsv_leaf(raw_tsv: str) -> bool:
    if _has_trailing_sep(raw_tsv):
        return True
    leaf = re.split(r"[/\\]", raw_tsv)[-1]
    return not bundle_contracts.is_safe_path_component(leaf, max_len=255) or not leaf.lower().endswith(".tsv")


def _is_unsafe_render_tsv_syntax(raw_tsv: str) -> bool:
    return (
        _has_ascii_control_char(raw_tsv)
        or _has_double_sep_prefix(raw_tsv)
        or _has_unsafe_colon(raw_tsv)
        or _is_windows_drive_relative(raw_tsv)
        or _has_reserved_dos_segment(raw_tsv)
        or _has_unsafe_render_tsv_leaf(raw_tsv)
    )


def _validate_render_tsv_rel_parts(rel_parts: Tuple[str, ...]) -> None:
    if not rel_parts:
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Field 'tsv' must stay inside results directory.")
    export_dir_lower = tsv_contracts.EXPORT_SUBDIR_NAME.lower()
    for seg in rel_parts:
        if seg.lower() == export_dir_lower:
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Refusing 'tsv' inside private export storage.")
        if not bundle_contracts.is_safe_path_component(seg, max_len=255):
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Invalid 'tsv' path.")
    if not rel_parts[-1].lower().endswith(".tsv"):
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Field 'tsv' must reference a '.tsv' file.")


def _raw_render_tsv_rel_parts(raw_tsv: str, results_abs: Path) -> Tuple[str, ...]:
    if not os.path.isabs(raw_tsv):
        return tuple(re.split(r"[/\\]", raw_tsv))
    norm_raw = raw_tsv.replace("/", os.sep).replace("\\", os.sep)
    norm_raw_case = os.path.normcase(norm_raw)
    for root_str in (str(results_abs), os.path.realpath(str(results_abs))):
        prefix = os.path.normcase(root_str.rstrip("\\/")) + os.sep
        if norm_raw_case.startswith(prefix):
            return tuple(norm_raw[len(prefix):].split(os.sep))
    raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Field 'tsv' must stay inside results directory.")


def _check_render_tsv_lexical_candidate(raw_tsv: str, results_abs: Path) -> Path:
    if _is_unsafe_render_tsv_syntax(raw_tsv):
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Invalid 'tsv' path.")
    _validate_render_tsv_rel_parts(_raw_render_tsv_rel_parts(raw_tsv, results_abs))
    joined = raw_tsv if os.path.isabs(raw_tsv) else str(results_abs / raw_tsv)
    cand_abs = Path(os.path.normpath(os.path.abspath(joined)))
    if cand_abs == results_abs or not cand_abs.is_relative_to(results_abs):
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Field 'tsv' must stay inside results directory.")
    _validate_render_tsv_rel_parts(cand_abs.relative_to(results_abs).parts)
    return cand_abs


def _check_render_tsv_ancestors(cand_abs: Path, results_abs: Path) -> None:
    cur = results_abs
    for seg in cand_abs.relative_to(results_abs).parts[:-1]:
        cur = cur / seg
        st = export_publication._lstat_or_missing(cur, label="render TSV parent")
        if st is not None and not export_publication._is_valid_real_dir(st):
            raise StructuredError(ErrorCode.INVALID_STATE, "Refusing 'tsv' through redirected parent directory.")


def _resolve_render_tsv_candidate(cand_abs: Path, results_abs: Path) -> Tuple[Path, Optional[os.stat_result]]:
    try:
        _check_render_tsv_ancestors(cand_abs, results_abs)
        st = export_publication._lstat_or_missing(cand_abs, label="render TSV")
        return Path(os.path.realpath(str(cand_abs))), st
    except (export_publication.ExportPublicationError, OSError, ValueError) as exc:
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Invalid 'tsv' path.") from exc


def _verify_render_tsv_realpath(cand_abs: Path, results_abs: Path) -> str:
    results_real = Path(os.path.realpath(str(results_abs)))
    cand_real, st = _resolve_render_tsv_candidate(cand_abs, results_abs)
    if cand_real == results_real or not cand_real.is_relative_to(results_real):
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Field 'tsv' must stay inside results directory.")
    _validate_render_tsv_rel_parts(cand_real.relative_to(results_real).parts)
    if st is not None and (not export_publication._is_valid_real_reg(st) or getattr(st, "st_nlink", 1) != 1):
        raise StructuredError(
            ErrorCode.INVALID_STATE,
            "Refusing 'tsv' through symlink, hardlink, or non-regular file.",
        )
    return str(cand_real)


def _validate_http_render_tsv(raw_tsv: Any, resolved_paths: Any, config: Any) -> Optional[str]:
    if raw_tsv is None or raw_tsv == "":
        return None
    if not isinstance(raw_tsv, str) or "\x00" in raw_tsv:
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Invalid 'tsv' path.")
    results_dir = resolve_results_dir(resolved_paths, config)
    if results_dir is None:
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Field 'tsv' cannot be resolved without results directory.")
    results_abs = Path(os.path.normpath(os.path.abspath(str(results_dir))))
    cand_abs = _check_render_tsv_lexical_candidate(raw_tsv, results_abs)
    return _verify_render_tsv_realpath(cand_abs, results_abs)


def _parse_session_create_body(body: Dict[str, Any]) -> Tuple[str, str, Optional[str], Optional[str]]:
    text = body.get('text', '')
    raw_lang = body.get('language', '')
    if not text:
        raise StructuredError(ErrorCode.MISSING_FIELD, "Missing 'text' in payload")
    if not raw_lang:
        raise StructuredError(ErrorCode.MISSING_FIELD, "Missing 'language' in payload")
    language = _validate_optional_http_language(raw_lang, field_name="language", allow_empty=False)
    target_lang = _validate_optional_http_language(body.get('target_lang'), field_name="target_lang")
    req_zid = _validate_optional_http_zid(body.get('zid'))
    return text, str(language), target_lang, req_zid


def _validate_create_session_identity(
    language: Any,
    target_lang: Any,
    zid: Any,
) -> Tuple[str, Optional[str], Optional[str]]:
    valid_lang = _validate_optional_http_language(language, field_name="language", allow_empty=False)
    valid_target = _validate_optional_http_language(target_lang, field_name="target_lang")
    valid_zid = _validate_optional_http_zid(zid)
    return str(valid_lang), valid_target, valid_zid


def _parse_session_status_zid(qs: Dict[str, List[str]]) -> str:
    raw_zid = qs.get('zid', [''])[0]
    if not raw_zid:
        raise StructuredError(ErrorCode.MISSING_FIELD, "Missing 'zid' query parameter")
    return _validate_http_session_zid(raw_zid, field_name="zid")


def _iter_contained_session_lock_files(results_dir: Optional[Path], zid: str) -> List[Path]:
    root_pair = _desk_module._resolve_results_root_for_lookup(results_dir)
    if root_pair is None or not _desk_module._is_safe_results_lookup_token(zid):
        return []
    results_path, results_real = root_pair
    if not results_path.exists():
        return []
    out: List[Path] = []
    for cand in sorted(results_path.glob(f"{zid}*.lock"), key=lambda p: p.name):
        verified = _desk_module._contained_existing_results_file(results_real, cand)
        if verified is not None:
            out.append(verified)
    return out


def _is_contained_session_lock_busy(results_dir: Optional[Path], zid: str) -> bool:
    return any(check_coordination_busy(lk) for lk in _iter_contained_session_lock_files(results_dir, zid))


def _validate_lookup_query_params(
    session_zid: Any,
    language: Any,
    target_lang: Any,
) -> Tuple[Optional[str], Optional[str], Optional[str], str]:
    valid_sid = _validate_http_session_zid(session_zid, field_name="session_zid") if session_zid else None
    valid_lang = _validate_optional_http_language(language, field_name="language", allow_empty=True)
    valid_target = _validate_optional_http_language(target_lang, field_name="target_lang", allow_empty=True)
    return valid_sid, valid_lang, valid_target, valid_target or 'ru'


def _parse_retext_body(body: Dict[str, Any]) -> Tuple[str, Optional[str], Optional[str]]:
    raw_sid = body.get('session_zid')
    if not raw_sid:
        raise StructuredError(ErrorCode.MISSING_FIELD, "Missing 'session_zid' in payload")
    return (
        _validate_http_session_zid(raw_sid, field_name="session_zid"),
        _validate_optional_http_language(body.get('language')),
        _validate_optional_http_zid(body.get('zid')),
    )


def _parse_reword_body_identity(body: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    raw_sid = body.get('session_zid')
    if not raw_sid:
        raise StructuredError(ErrorCode.MISSING_FIELD, "Missing 'session_zid' in payload")
    return (
        _validate_http_session_zid(raw_sid, field_name="session_zid"),
        _validate_optional_http_language(body.get('language')),
    )


def _parse_retry_body_identity(
    body: Dict[str, Any],
) -> Tuple[str, Optional[str], Optional[str], Optional[str], Optional[str]]:
    raw_sid = body.get('session_zid') or body.get('zid')
    if not raw_sid:
        raise StructuredError(ErrorCode.MISSING_FIELD, "Missing 'session_zid' in payload")
    return (
        _validate_http_session_zid(raw_sid, field_name="session_zid"),
        _validate_optional_http_zid(body.get('zid')),
        _validate_optional_http_language(body.get('language')),
        _validate_optional_http_language(body.get('target_lang'), field_name="target_lang"),
        _validate_optional_http_trace_id(body.get('trace_id')),
    )


def _parse_progressive_enqueue_body(
    body: Dict[str, Any],
) -> Tuple[str, str, str, Optional[str], Optional[str]]:
    raw_sid = body.get('session_zid') or body.get('zid')
    if not raw_sid:
        raise StructuredError(ErrorCode.MISSING_FIELD, "Missing 'session_zid' in payload")
    return (
        _validate_http_session_zid(raw_sid, field_name="session_zid"),
        _validate_optional_http_language(body.get('language')) or 'en',
        _validate_optional_http_language(body.get('target_lang'), field_name="target_lang") or 'ru',
        _validate_optional_http_zid(body.get('zid')),
        _validate_optional_http_trace_id(body.get('trace_id')),
    )


def _first_body_or_qs_value(body: Dict[str, Any], qs: Dict[str, List[str]], keys: Sequence[str]) -> Any:
    for key in keys:
        val = body.get(key)
        if val:
            return val
    for key in keys:
        vals = qs.get(key)
        if vals and vals[0]:
            return vals[0]
    return None


def _parse_render_identity(
    body: Dict[str, Any],
    qs: Dict[str, List[str]],
    resolved_paths: Any,
    config: Any,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    raw_sid = _first_body_or_qs_value(body, qs, ('session_zid', 'zid'))
    raw_lang = _first_body_or_qs_value(body, qs, ('language', 'lang'))
    raw_tsv = _first_body_or_qs_value(body, qs, ('tsv',))
    session_zid = _validate_http_session_zid(raw_sid, field_name="session_zid") if raw_sid else None
    language = _validate_optional_http_language(raw_lang) if raw_lang is not None else None
    tsv_path = _validate_http_render_tsv(raw_tsv, resolved_paths, config)
    return session_zid, language, tsv_path


def _parse_tag_identity(body: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    raw_sid = body["session_zid"]
    sid = raw_sid.strip() if isinstance(raw_sid, str) else raw_sid
    session_zid = _validate_http_session_zid(sid, field_name="session_zid")
    language = _validate_optional_http_language(body["language"], field_name="language", allow_empty=False)
    return session_zid, language


_ADMIN_DB_SECURITY_ERROR_CODES: Dict[str, ErrorCode] = {
    "NOT_FOUND": ErrorCode.NOT_FOUND,
    "ROW_STALE": ErrorCode.ROW_STALE,
    "INVALID_STATE": ErrorCode.INVALID_STATE,
    "INVALID_PAYLOAD": ErrorCode.INVALID_PAYLOAD,
}


def _call_admin_db(fn: Callable[[], Any]) -> Any:
    try:
        return fn()
    except QuerySecurityError as sec_err:
        code = _ADMIN_DB_SECURITY_ERROR_CODES.get(sec_err.error_code, ErrorCode.INVALID_PAYLOAD)
        raise StructuredError(code, str(sec_err)) from sec_err
    except QueryExecutionError as exec_err:
        code = getattr(ErrorCode, exec_err.error_code, ErrorCode.INVALID_STATE)
        raise StructuredError(code, str(exec_err), getattr(exec_err, "details", None)) from exec_err


def _parse_scalar_retry_row_id(raw_row_ids: Any) -> int:
    if isinstance(raw_row_ids, int) and raw_row_ids >= 0:
        return raw_row_ids
    if isinstance(raw_row_ids, str) and raw_row_ids.isascii() and raw_row_ids.isdigit():
        return int(raw_row_ids)
    raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Field 'row_ids' must be a list or non-negative integer")


def _parse_retry_row_ids(raw_row_ids: Any) -> Any:
    if raw_row_ids is None or isinstance(raw_row_ids, list):
        return raw_row_ids
    if isinstance(raw_row_ids, bool):
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Field 'row_ids' must be a list or non-negative integer")
    return [_parse_scalar_retry_row_id(raw_row_ids)]


def _strip_fragment_tokens(fragment: str) -> str:
    if not fragment:
        return ''
    kept = [
        part for part in fragment.split('&')
        if part.split('=', 1)[0].strip().lower() not in ('token', 'api_token')
    ]
    return '&'.join(kept)


def _resolve_local_spawn_url(raw_url: Any, base_url: str) -> urllib.parse.SplitResult:
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Tab URL must be a non-empty string")
    text = raw_url.strip()
    if text.startswith('//'):
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, "External or scheme-relative tab URLs are forbidden")
    parsed_raw = urllib.parse.urlsplit(text)
    if not (parsed_raw.scheme or parsed_raw.netloc):
        prefix = '' if text.startswith('/') else '/'
        return urllib.parse.urlsplit(f"{base_url}{prefix}{text}")
    return parsed_raw


def _sanitize_spawn_tab_url(raw_url: Any, base_url: str, allowed_hosts: set) -> str:
    parsed = _resolve_local_spawn_url(raw_url, base_url)
    if parsed.scheme.lower() != 'http' or parsed.netloc.lower() not in allowed_hosts:
        raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Tab URL must target the local controller origin")
    clean_params = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in ('token', 'api_token')
    ]
    return urllib.parse.urlunsplit((
        parsed.scheme.lower(),
        parsed.netloc,
        parsed.path,
        urllib.parse.urlencode(clean_params),
        _strip_fragment_tokens(parsed.fragment),
    ))


def _resolve_render_tsv_path(adapter, session_zid, restored, slug, sess_lang, resolved_paths, config):
    if getattr(adapter, 'backend_name', '') == 'sqlite':
        return str(session_zid)
    restored_tsv = restored.get("tsv_path") if isinstance(restored, dict) else None
    if restored_tsv:
        return Path(restored_tsv)
    results_dir = resolve_results_dir(resolved_paths, config)
    slug_suffix = f"-{slug}" if slug else ""
    return results_dir / f"{session_zid}{slug_suffix}.{sess_lang}.tsv"


def _read_warm_db_sentences_raw(db: Any, zid: str) -> List[Dict[str, Any]]:
    with db.get_connection(read_only=True) as ro_conn:
        bundle = db.get_session_bundle(zid, connection=ro_conn)
        if isinstance(bundle, dict) and isinstance(bundle.get("sentences"), list):
            return bundle["sentences"]
        if hasattr(db, "get_sentences_by_session"):
            sents = db.get_sentences_by_session(zid)
            return sents if isinstance(sents, list) else []
        return []


def _load_warm_cache_db_sentences(storage_adapter: Any, zid: str) -> List[Dict[str, Any]]:
    try:
        return _read_warm_db_sentences_raw(storage_adapter.db, zid)
    except (sqlite3.Error, QueryExecutionError) as db_err:
        raise StructuredError(ErrorCode.CONFIGURATION_ERROR, f"SQLite storage unavailable: {db_err}") from db_err
    except OSError as io_err:
        raise StructuredError(ErrorCode.CONFIGURATION_ERROR, f"Storage I/O unavailable: {io_err}") from io_err
    except StructuredError as struct_err:
        if struct_err.error_code == ErrorCode.NOT_FOUND:
            return []
        raise


def _load_tsv_fallback_snapshot(
    storage_adapter: Any, zid: str, tsv_path: Path
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    try:
        _, headers, data_rows = storage_adapter.load_tsv_rows(tsv_path)
        return True, {
            "session_zid": zid,
            "headers": headers,
            "data_rows": data_rows,
            "tsv_path": tsv_path,
        }
    except FileNotFoundError:
        return False, None
    except (OSError, UnicodeDecodeError) as io_err:
        raise StructuredError(ErrorCode.CONFIGURATION_ERROR, f"Storage I/O unavailable: {io_err}") from io_err


def _restore_tsv_session_for_status(
    storage_adapter: Any, zid: str, results_dir: Optional[Path], tsv_path: Path
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    try:
        return True, storage_adapter.restore_session(zid, results_dir=results_dir)
    except FileNotFoundError:
        return False, None
    except (OSError, UnicodeDecodeError) as io_err:
        raise StructuredError(ErrorCode.CONFIGURATION_ERROR, f"Storage I/O unavailable: {io_err}") from io_err
    except StructuredError as struct_err:
        if struct_err.error_code != ErrorCode.NOT_FOUND:
            raise
        return _load_tsv_fallback_snapshot(storage_adapter, zid, tsv_path)


class _ProjectZidCollisionRetry(Exception):
    """Internal retry sentinel when a server-generated materialization ZID collides."""


class ControllerRequestHandler(BaseHTTPRequestHandler):
    """
    Central Controller daemon request handler supporting REST API, process supervision,
    and Server-Sent Events (SSE) streaming.
    """

    def setup(self):
        super().setup()
        self.connection.settimeout(30.0)

    def address_string(self):
        # Override to bypass reverse DNS lookups (<1ms localhost dispatch)
        return self.client_address[0]

    def log_message(self, format_str, *args):
        # Suppress access logs for health probes to avoid log spam
        path = getattr(self, 'path', '')
        if path and ('/health' in path or '/events' in path):
            return
        rendered = _redact_url_tokens(format_str % args if args else str(format_str))
        logger.info("%s - - [%s] %s" % (self.address_string(), self.log_date_time_string(), rendered))

    def log_error(self, format_str, *args):
        rendered = _redact_url_tokens(format_str % args if args else str(format_str))
        logger.error("%s - - [%s] %s" % (self.address_string(), self.log_date_time_string(), rendered))

    _GOLDENDICT_ARTICLE_SCHEMES = frozenset({
        'gdlookup', 'gdprg', 'gdweb', 'gdau', 'gdobj', 'bres', 'qrc',
        'iframe-http', 'iframe-https',
    })

    def _send_cors_headers(self):
        origin = self._single_header('Origin')
        if isinstance(origin, str) and self._origin_allowed(origin):
            self.send_header('Access-Control-Allow-Origin', origin)
            self.send_header('Vary', 'Origin')
            pna = (self._single_header('Access-Control-Request-Private-Network') or '').strip().lower()
            if pna == 'true':
                self.send_header('Access-Control-Allow-Private-Network', 'true')
        self.send_header(
            'Access-Control-Allow-Headers',
            f'X-API-Token, X-ZID, {ADMIN_MEMBERSHIP_HEADER}, Content-Type, Authorization',
        )
        self.send_header(
            'Access-Control-Expose-Headers',
            'X-Desk-TSV-Row-Count, Content-Disposition, X-Kardenwort-Restore-Warnings',
        )
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')

    @staticmethod
    def _is_loopback_host(host: str) -> bool:
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False

    @classmethod
    def _is_goldendict_article_origin(cls, origin) -> bool:
        if not isinstance(origin, str):
            return False
        parsed = urllib.parse.urlparse(origin)
        if parsed.scheme.lower() not in cls._GOLDENDICT_ARTICLE_SCHEMES:
            return False
        host = (parsed.hostname or '').lower()
        return host in ('', 'localhost') or cls._is_loopback_host(host)

    @classmethod
    def _origin_allowed(cls, origin):
        if origin == 'null' or cls._is_goldendict_article_origin(origin):
            return True  # Opaque/GoldenDict article requests additionally require a token header.
        parsed = urllib.parse.urlparse(origin)
        if parsed.scheme not in ('http', 'https'):
            return False
        host = (parsed.hostname or '').lower()
        return host == 'localhost' or cls._is_loopback_host(host)

    _GOLDENDICT_FRAME_ANCESTORS = "gdlookup: gdprg: gdweb: gdau: gdobj: bres: qrc: iframe-http: iframe-https:"
    _GOLDENDICT_FORBIDDEN_LOOKUP_KEYS = frozenset(('session_zid', 'zid', 'project_id', 'project'))
    _DEFAULT_LOOKUP_SECTIONS = ('source', 'translation', 'lemmas')
    _DEFAULT_LOOKUP_COLUMNS = ('inflected', 'lemma', 'translation', 'ipa', 'morphology', 'pos', 'gender')

    def _configured_goldendict_host(self) -> str:
        gd = getattr(self.server, 'goldendict', None)
        val = gd.get('server_host') if isinstance(gd, dict) else None
        return val.strip() if isinstance(val, str) else ''

    def _bound_server_host(self) -> str:
        addr = getattr(self.server, 'server_address', None)
        host = str(addr[0]).strip() if addr else ''
        if host in ('', 'None', '0.0.0.0'):
            return normalize_loopback_connect_host(self._configured_goldendict_host() or host)
        return normalize_loopback_connect_host(host)

    def _bound_server_port(self) -> int:
        port = getattr(self.server, 'server_port', None)
        if port:
            return int(port)
        addr = getattr(self.server, 'server_address', None)
        return int(addr[1]) if addr and len(addr) > 1 else 18335

    def _lookup_goldendict_options(
        self,
        *,
        theme: Optional[str] = None,
        default_theme: Optional[str] = None,
        include_defaults: bool = True,
        api_token: Optional[str] = None,
    ) -> dict:
        gd = dict(self.server.goldendict) if getattr(self.server, 'goldendict', None) else {}
        if include_defaults:
            gd.setdefault('sections', list(self._DEFAULT_LOOKUP_SECTIONS))
            gd.setdefault('lemma_columns', list(self._DEFAULT_LOOKUP_COLUMNS))
            gd.setdefault('heading_source', '__default__')
            gd.setdefault('heading_translation', '__default__')
            gd.setdefault('heading_lemmas', '__default__')
            gd.setdefault('run_intellifiller', False)
        if theme is not None:
            gd['theme'] = theme
        elif default_theme is not None:
            gd.setdefault('theme', default_theme)
        gd['server_enabled'] = True
        gd['server_host'] = self._bound_server_host()
        gd['server_port'] = self._bound_server_port()
        if api_token is None:
            gd.pop('server_api_key', None)
        else:
            gd['server_api_key'] = api_token
        return gd

    @classmethod
    def _requires_origin_token(cls, origin) -> bool:
        return origin == 'null' or cls._is_goldendict_article_origin(origin)

    def _is_own_controller_origin(self, value: str) -> bool:
        host_raw = self._single_header('Host')
        if not isinstance(host_raw, str):
            return False
        host_l = host_raw.lower()
        if host_l not in self._allowed_controller_hosts():
            return False
        parsed = urllib.parse.urlparse(value.strip())
        return parsed.scheme.lower() in ('http', 'https') and parsed.netloc.lower() == host_l

    def _is_goldendict_iframe_origin_or_referer(self, value) -> bool:
        if value is None:
            return True
        if not isinstance(value, str) or not value.strip():
            return False
        return self._is_goldendict_article_origin(value.strip()) or self._is_own_controller_origin(value)

    @classmethod
    def _is_goldendict_client_identity(cls, referer, user_agent) -> bool:
        if isinstance(referer, str) and cls._is_goldendict_article_origin(referer.strip()):
            return True
        if not isinstance(user_agent, str):
            return False
        ua_l = user_agent.lower()
        return 'qtwebengine/' in ua_l or 'goldendict' in ua_l

    @classmethod
    def _is_goldendict_text_lookup_query(cls, qs) -> bool:
        if not isinstance(qs, dict) or cls._GOLDENDICT_FORBIDDEN_LOOKUP_KEYS.intersection(qs):
            return False
        values = qs.get('text')
        if not values:
            return False
        return isinstance(values[0], str) and bool(values[0].strip())

    def _resolve_lookup_query(self, qs: Optional[dict]) -> dict:
        if isinstance(qs, dict):
            return qs
        parsed = urllib.parse.urlparse(getattr(self, 'path', '') or '')
        return urllib.parse.parse_qs(parsed.query)

    def _has_valid_goldendict_fetch_metadata(self) -> bool:
        if self._single_header('Sec-Fetch-Mode') != 'navigate':
            return False
        dest = self._single_header('Sec-Fetch-Dest')
        site = self._single_header('Sec-Fetch-Site')
        if dest == 'iframe':
            return site in ('cross-site', 'same-origin', 'none')
        if dest == 'document':
            return site in ('same-origin', 'none')
        return False

    def _has_trusted_cross_site_goldendict_referer(self, referer, user_agent) -> bool:
        if not isinstance(referer, str) or not referer.strip():
            return False
        if self._is_goldendict_article_origin(referer.strip()):
            return True
        ua_l = user_agent.lower() if isinstance(user_agent, str) else ''
        return self._is_own_controller_origin(referer) and 'goldendict' in ua_l

    def _has_valid_goldendict_iframe_proof(self, referer) -> bool:
        if self._has_valid_goldendict_fetch_metadata():
            if self._single_header('Sec-Fetch-Site') == 'cross-site':
                return self._has_trusted_cross_site_goldendict_referer(
                    referer, self._single_header('User-Agent')
                )
            return True
        if any(self._single_header(h) is not None for h in ('Sec-Fetch-Mode', 'Sec-Fetch-Dest', 'Sec-Fetch-Site')):
            return False
        return isinstance(referer, str) and self._is_goldendict_article_origin(referer.strip())

    def _is_goldendict_website_lookup(self, path: str, method: str, qs: Optional[dict] = None) -> bool:
        if (path, method) != ('/lookup', 'GET'):
            return False
        if not self._is_goldendict_text_lookup_query(self._resolve_lookup_query(qs)):
            return False
        origin = self._single_header('Origin')
        referer = self._single_header('Referer')
        if not self._is_goldendict_iframe_origin_or_referer(origin):
            return False
        if not self._is_goldendict_iframe_origin_or_referer(referer):
            return False
        if not self._is_goldendict_client_identity(referer, self._single_header('User-Agent')):
            return False
        return self._has_valid_goldendict_iframe_proof(referer)

    def _validate_request_origin(self):
        if not ipaddress.ip_address(self.client_address[0]).is_loopback:
            raise StructuredError(ErrorCode.UNAUTHORIZED, 'Controller requires a loopback client')
        origin = self._single_header('Origin')
        if origin is False:
            raise StructuredError(ErrorCode.UNAUTHORIZED, 'Duplicate Origin header is not allowed')
        if origin and not self._origin_allowed(origin):
            raise StructuredError(ErrorCode.UNAUTHORIZED, 'Article origin is not allowed')
        if self._requires_origin_token(origin) and self.command != 'OPTIONS':
            self._authenticate_token(require_configured=True, capture_preferences=False)

    def _is_credential_bearing_request(self) -> bool:
        raw_path = getattr(self, 'path', '') or ''
        parsed = urllib.parse.urlparse(raw_path)
        path = parsed.path
        if path in (
            '/api/v1/render', '/render', '/verify-language',
            '/api/v1/lookup', '/lookup', '/session/render',
            '/session/create', '/admin', '/admin/',
        ):
            return True
        if path == '/':
            qs = urllib.parse.parse_qs(parsed.query)
            return any(qs.get(k, [None])[0] for k in ('text', 'session_zid', 'zid', 'project_id', 'project'))
        return False

    def do_OPTIONS(self):
        try:
            self._validate_request_origin()
            self._reject_query_token_param()
        except StructuredError as error:
            self._send_error_json(403, error.error_code, error.message)
            return
        self.send_response(204)
        if self._is_credential_bearing_request():
            self._send_credential_cors_headers(allow_opaque=True)
        else:
            self._send_cors_headers()
        self.end_headers()

    def _send_json(self, status_code: int, data_obj: dict, *, credential_bearing: bool = False):
        body = json.dumps({"status": "success", "data": data_obj}, ensure_ascii=False).encode('utf-8')
        self._send_bytes(status_code, body, 'application/json; charset=utf-8', credential_bearing=credential_bearing)

    def _send_error_json(self, status_code: int, error_code, message: str, details=None, zid=None, extra_headers=None):
        headers_out = dict(extra_headers or {})
        clean_details = dict(details) if isinstance(details, dict) else details
        if status_code == 405:
            allow_header = None
            if isinstance(clean_details, dict) and '_allow' in clean_details:
                allow_header = clean_details.pop('_allow')
            if not allow_header:
                parsed_p = urllib.parse.urlparse(getattr(self, 'path', '') or '').path
                allowed = _allowed_methods_for_path(parsed_p)
                if allowed:
                    allow_header = ', '.join(allowed)
            if allow_header:
                headers_out['Allow'] = allow_header
        payload = {
            "status": "error",
            "error_code": error_code.value if hasattr(error_code, 'value') else str(error_code),
            "message": message,
            "zid": zid or generate_server_zid(self.server),
        }
        if isinstance(clean_details, dict) and clean_details.get("trace_id"):
            payload["trace_id"] = clean_details["trace_id"]
        if clean_details:
            payload["details"] = clean_details
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        is_cred = self._is_credential_bearing_request()
        self._send_bytes(
            status_code,
            body,
            'application/json; charset=utf-8',
            credential_bearing=is_cred,
            allow_opaque_cors=False,
            extra_headers=headers_out,
        )

    def _send_credential_cors_headers(self, *, allow_opaque: bool = True):
        origin = self._single_header('Origin')
        host_val = self._single_header('Host')
        if isinstance(origin, str) and isinstance(host_val, str):
            host_l = host_val.lower()
            if (allow_opaque and origin == 'null') or origin.lower() in (f'http://{host_l}', f'https://{host_l}'):
                self.send_header('Access-Control-Allow-Origin', origin)
                self.send_header('Vary', 'Origin')
        self.send_header(
            'Access-Control-Allow-Headers',
            f'X-API-Token, X-ZID, {ADMIN_MEMBERSHIP_HEADER}, Content-Type, Authorization',
        )
        self.send_header(
            'Access-Control-Expose-Headers',
            'X-Desk-TSV-Row-Count, Content-Disposition, X-Kardenwort-Restore-Warnings',
        )
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')

    def _send_bytes(self, status_code, body, content_type, *, credential_bearing: bool = False, allow_opaque_cors: bool = True, extra_headers=None):
        try:
            self.send_response(status_code)
            if credential_bearing:
                self._send_credential_cors_headers(allow_opaque=allow_opaque_cors)
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Referrer-Policy', 'no-referrer')
                if 'Content-Security-Policy' not in (extra_headers or {}):
                    self.send_header('Content-Security-Policy', "frame-ancestors 'none'")
            else:
                self._send_cors_headers()
            for hdr_name, hdr_val in (extra_headers or {}).items():
                self.send_header(hdr_name, hdr_val)
            if getattr(self, 'close_connection', False):
                self.send_header('Connection', 'close')
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            if content_type.startswith('audio/'):
                self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError):
            self.close_connection = True
            logger.debug('Peer disconnected or timed out during response to %s', self.path)

    def _send_credential_html(self, html_text: str, *, frame_ancestors: str = "'none'"):
        body = html_text.encode('utf-8')
        try:
            self.send_response(200)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Security-Policy', f"frame-ancestors {frame_ancestors}")
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError):
            self.close_connection = True
            logger.debug('Peer disconnected or timed out during HTML response to %s', self.path)

    def _audio_request(self, path):
        if not str(getattr(self.server, 'api_key', '') or '').strip():
            self._authenticate_token(require_configured=True)
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)
        try:
            result = execute_audio(body, self.server.resolved_paths, self.server.config,
                self.connection, WindowsJobObject, synthesize=path == '/api/v1/audio/synthesize')
        except AudioError as error:
            raise StructuredError(ErrorCode(error.code), str(error)) from error
        if isinstance(result, dict):
            self._send_json(200, result)
        else:
            data, content_type = result
            self._send_bytes(200, data, content_type)

    def _send_state_conflict_json(self, current):
        conflict_data = {"ok": False, "error_code": ErrorCode.ROW_STALE.value, "current": current}
        payload = {
            "status": "error",
            "ok": False,
            "error_code": ErrorCode.ROW_STALE.value,
            "message": "State revision conflict",
            "zid": generate_server_zid(self.server),
            "current": current,
            "data": conflict_data,
        }
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self._send_bytes(
            409,
            body,
            'application/json; charset=utf-8',
            credential_bearing=self._is_credential_bearing_request(),
            allow_opaque_cors=False,
        )

    def _state_request(self, method: str, path: str, qs: Any = None, match: Any = None):
        _ = qs, match
        body = self._read_json_body() if method == 'POST' else {}
        if method != 'GET':
            self._authenticate_token(body, require_configured=True)
        try:
            if not getattr(self.server, 'ui_cfg', None):
                self.server.ui_cfg = resolve_ui_config(self.server.config)
            result = dispatch_state(self.server, path, method, body)
        except (PreferenceConflict, ClientViewConflict) as error:
            self._send_state_conflict_json(error.current)
            return
        except ValueError as error:
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, str(error)) from error
        except (sqlite3.Error, QueryExecutionError) as error:
            raise StructuredError(ErrorCode.CONFIGURATION_ERROR, 'SQLite state is unavailable') from error
        self._project_state_effect(path, result)
        self._send_json(200, result)

    def _project_state_effect(self, path, result):
        if path == '/api/v1/set-language':
            spawn_ahk(['--set-language', result['language']], base_dir=self.server.resolved_paths.get('base_dir'))

    def _reject_transfer_encoding(self):
        if self.headers.get_all('Transfer-Encoding'):
            self.close_connection = True
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Transfer-Encoding is not supported")

    def _parse_bounded_content_length(self, max_bytes: int) -> int:
        self._reject_transfer_encoding()
        raw_header = self._single_header('Content-Length')
        if raw_header is None:
            return 0
        if raw_header is False or not raw_header.isascii() or not raw_header.isdigit():
            self.close_connection = True
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Invalid Content-Length header")
        content_length = int(raw_header)
        if content_length > max_bytes:
            self.close_connection = True
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, f"Payload size exceeds {max_bytes} byte limit")
        return content_length

    def _read_bounded_body(self, max_bytes: int) -> bytes:
        content_length = self._parse_bounded_content_length(max_bytes)
        self._body_consumed = True
        if content_length == 0:
            return b""
        raw_body = self.rfile.read(content_length)
        if len(raw_body) != content_length:
            self.close_connection = True
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Incomplete request body")
        return raw_body

    def _read_json_body(self, max_bytes: int = 1024 * 1024) -> dict:
        raw_body = self._read_bounded_body(max_bytes)
        if not raw_body:
            return {}
        try:
            parsed = json.loads(raw_body.decode('utf-8'))
        except Exception as e:
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, f"Malformed JSON payload: {e}")
        if not isinstance(parsed, dict):
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, "JSON payload must be an object")
        return parsed

    def _extract_provided_token(self, body_data=None):
        provided_token = self.headers.get('X-API-Token') or self.headers.get('X-API-Key')
        if not provided_token:
            auth_header = self.headers.get('Authorization', '')
            if auth_header.startswith('Bearer '):
                provided_token = auth_header[7:].strip()
        if not provided_token and body_data and isinstance(body_data, dict):
            if 'token' in body_data:
                raw_body_token = body_data['token']
                if raw_body_token is not None and not isinstance(raw_body_token, str):
                    raise StructuredError(ErrorCode.UNAUTHORIZED, "API authentication token must be a string")
                provided_token = raw_body_token
        return provided_token

    def _single_header(self, name: str):
        values = self.headers.get_all(name)
        if not values:
            return None
        if len(values) != 1:
            return False
        return values[0].strip()

    def _allowed_controller_hosts(self) -> set:
        port = getattr(self.server, 'server_port', None) or (
            self.server.server_address[1] if hasattr(self.server, 'server_address') else 18335
        )
        hosts = {f'127.0.0.1:{port}', f'localhost:{port}', f'[::1]:{port}'}
        bound = self.server.server_address[0] if hasattr(self.server, 'server_address') else ''
        if bound and bound not in ('0.0.0.0', '::', ''):
            hosts.add(f'{_format_http_host(bound).lower()}:{port}')
        return hosts

    def _enter_admitted_preferences(self):
        stack = getattr(self, '_pref_stack', None)
        if stack is None or getattr(self, '_pref_entered', False):
            return
        parsed_path = getattr(self, '_parsed_path', None)
        if parsed_path is None:
            parsed_path = urllib.parse.urlparse(getattr(self, 'path', '') or '').path
        if request_preference_scope(parsed_path):
            stack.enter_context(preference_operation(self.server.config, self.server.resolved_paths))
            self._pref_entered = True

    def _is_valid_browser_document_navigation(self, method: str, host_val: str) -> bool:
        if method != 'GET':
            return False
        mode = self._single_header('Sec-Fetch-Mode')
        dest = self._single_header('Sec-Fetch-Dest')
        site = self._single_header('Sec-Fetch-Site')
        if mode != 'navigate' or dest != 'document' or site not in ('none', 'same-origin'):
            return False
        origin = self._single_header('Origin')
        if origin is False:
            return False
        if origin is not None:
            return origin.lower() in (f'http://{host_val}', f'https://{host_val}')
        return True

    def _require_credential_admission(
        self,
        method: str,
        body_data=None,
        *,
        allow_browser_nav: bool,
        allow_goldendict_iframe: bool = False,
    ) -> str:
        host_raw = self._single_header('Host')
        if not isinstance(host_raw, str) or host_raw.lower() not in self._allowed_controller_hosts():
            raise StructuredError(ErrorCode.UNAUTHORIZED, "Invalid or ambiguous controller Host header")
        host_val = host_raw.lower()

        api_key = str(getattr(self.server, 'api_key', '') or '').strip()
        if not api_key:
            if allow_browser_nav and self._is_valid_browser_document_navigation(method, host_val):
                self._enter_admitted_preferences()
                return ""
            if not allow_browser_nav or allow_goldendict_iframe:
                raise StructuredError(ErrorCode.TOKEN_NOT_CONFIGURED, "Controller authentication token is not configured")
            raise StructuredError(ErrorCode.UNAUTHORIZED, "Document request requires own-origin browser navigation")

        provided_token = self._extract_provided_token(body_data=body_data)
        if provided_token:
            if not _tokens_match(provided_token, api_key):
                raise StructuredError(ErrorCode.UNAUTHORIZED, "Invalid or missing API authentication token")
            self._enter_admitted_preferences()
            return api_key

        if allow_browser_nav and self._is_valid_browser_document_navigation(method, host_val):
            self._enter_admitted_preferences()
            return api_key

        if allow_goldendict_iframe:
            self._enter_admitted_preferences()
            return api_key

        raise StructuredError(ErrorCode.UNAUTHORIZED, "Invalid or missing API authentication token")

    def _authenticate_token(self, body_data=None, *, require_configured: bool = True, capture_preferences: bool = True):
        api_key = str(getattr(self.server, 'api_key', '') or '').strip()
        if not api_key:
            if require_configured:
                raise StructuredError(ErrorCode.TOKEN_NOT_CONFIGURED, "Controller authentication token is not configured")
            if capture_preferences:
                self._enter_admitted_preferences()
            return

        provided_token = self._extract_provided_token(body_data=body_data)

        if not provided_token or not _tokens_match(provided_token, api_key):
            raise StructuredError(ErrorCode.UNAUTHORIZED, "Invalid or missing API authentication token")
        if capture_preferences:
            self._enter_admitted_preferences()

    def _serve_static_file(self, file_path: Path):
        if not file_path.is_file():
            raise StructuredError(ErrorCode.NOT_FOUND, f"File not found: {file_path.name}")

        ext = file_path.suffix.lower()
        content_types = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".json": "application/json; charset=utf-8",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".svg": "image/svg+xml",
            ".ico": "image/x-icon",
            ".sql": "text/plain; charset=utf-8",
        }
        content_type = content_types.get(ext, "application/octet-stream")

        try:
            with open(file_path, "rb") as f:
                content = f.read()
        except Exception as e:
            raise StructuredError(ErrorCode.SERVER_ERROR, f"Failed to read file: {e}")

        self._send_bytes(200, content, content_type)

    def _drain_small_unread_body(self):
        if getattr(self, '_body_consumed', False) or self.headers.get_all('Transfer-Encoding'):
            return
        raw_cl = self._single_header('Content-Length')
        if isinstance(raw_cl, str) and raw_cl.isascii() and raw_cl.isdigit():
            cl_int = int(raw_cl)
            if 0 < cl_int <= 65536:
                try:
                    self.rfile.read(cl_int)
                except (OSError, ValueError) as drain_err:
                    logger.debug("Unread HTTP request body drain skipped: %s", drain_err)
        self._body_consumed = True

    def _handle_method(self, method: str):
        self._body_consumed = False
        try:
            with ExitStack() as stack:
                self._pref_stack = stack
                self._pref_entered = False
                self._dispatch_route(method)
        except StructuredError as se:
            self._drain_small_unread_body()
            status_code = ERROR_STATUS_MATRIX.get(se.error_code, 500)
            secrets = _controller_error_secrets(getattr(self, 'server', None))
            safe_msg = _redact_unhandled_error(se.message, secrets)
            safe_details = _redact_structured_details(se.details, secrets)
            self._send_error_json(status_code, se.error_code, safe_msg, safe_details)
        except Exception as e:
            self._drain_small_unread_body()
            secrets = _controller_error_secrets(getattr(self, 'server', None))
            safe_path = _redact_url_tokens(getattr(self, 'path', ''))
            safe_err = _redact_unhandled_error(str(e), secrets)
            safe_tb = _redact_unhandled_error(traceback.format_exc(), secrets)
            logger.error(f"Unhandled Controller error on {method} {safe_path}: {safe_err}\n{safe_tb}")
            self._send_error_json(500, ErrorCode.SERVER_ERROR, f"Internal server error: {safe_err}")
        finally:
            self._pref_stack = None
            self._pref_entered = False

    def do_GET(self):
        self._handle_method('GET')

    def do_POST(self):
        self._handle_method('POST')

    def do_PUT(self):
        self._handle_method('PUT')

    def do_DELETE(self):
        self._handle_method('DELETE')

    def do_PATCH(self):
        self._handle_method('PATCH')

    def do_HEAD(self):
        self._handle_method('HEAD')

    def _event_dispatcher(self):
        return getattr(self.server, 'streams', None) or EventDispatcher.get_instance()

    def _stream_sse_queue(self, dispatcher, q, init_payload: Dict[str, Any], cleanup_fn, log_label: str):
        try:
            self.send_response(200)
            self._send_cors_headers()
            self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
            self.send_header('Cache-Control', 'no-cache')
            self.send_header('Connection', 'keep-alive')
            self.end_headers()
            init_data = json.dumps(init_payload)
            self.wfile.write(f"data: {init_data}\n\n".encode('utf-8'))
            self.wfile.flush()
            stopping = getattr(dispatcher, 'stopping', None)
            while stopping is None or not stopping.is_set():
                try:
                    event = q.get(timeout=10.0)
                    if event is STREAM_CLOSED:
                        self.close_connection = True
                        break
                    msg = f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                    self.wfile.write(msg.encode('utf-8'))
                    self.wfile.flush()
                except queue.Empty:
                    # Heartbeat comment to detect client disconnection
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except OSError as exc:
            if not _is_expected_sse_disconnect(exc):
                raise
            self.close_connection = True
            logger.debug('Peer disconnected during event stream for %s', log_label)
        finally:
            cleanup_fn()

    def _handle_sse_events(self, zid: str):
        """Streams Server-Sent Events (SSE) for the specified session ZID."""
        dispatcher = self._event_dispatcher()
        q = dispatcher.register(zid)
        init_payload = {"type": "connected", "session_zid": zid, "time": time.time()}
        self._stream_sse_queue(dispatcher, q, init_payload, lambda: dispatcher.unregister(zid, q), zid)

    def _handle_multiplexed_sse_events(self, stream_id: str, zids: List[str]):
        """Streams multiplexed Server-Sent Events (SSE) across multiple session ZIDs on one socket."""
        dispatcher = self._event_dispatcher()
        q = dispatcher.register_stream(stream_id, zids)
        init_payload = {
            "type": "connected",
            "stream_id": stream_id,
            "sessions": zids,
            "session_zid": zids[0] if zids else "",
            "time": time.time(),
        }
        self._stream_sse_queue(
            dispatcher,
            q,
            init_payload,
            lambda: dispatcher.unregister_stream(stream_id, q),
            f"stream:{stream_id}",
        )

    def _snapshot_session_manifest(self, session_zid: str, language: Optional[str] = None):
        arbiter = getattr(self.server, 'arbiter', None)
        if not arbiter:
            return None
        with arbiter._lock:
            sess = arbiter.sessions.get(session_zid)
            if not sess or not sess.get("headers") or sess.get("data_rows") is None:
                return None
            return (
                list(sess["headers"]),
                list(map(list, sess["data_rows"])),
                sess.get("language") or language,
                sess.get("role_fields"),
                sess.get("text") or "",
            )

    def _session_rendered_manifest(self, session_zid: str, language: Optional[str] = None):
        snap = self._snapshot_session_manifest(session_zid, language)
        if not snap:
            return None, ""
        headers, rows, sess_lang, role_fields, source = snap
        cfg = operation_configuration(self.server.config)
        display_rows = sort_session_data_rows(
            rows, headers, sess_lang, cfg, self.server.resolved_paths, role_fields=role_fields
        )
        return (headers, display_rows), source

    def _parse_export_request(self, body: Dict[str, Any], require_selected_field: bool) -> Dict[str, Any]:
        session_zid = body.get('session_zid')
        if not session_zid:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing 'session_zid' in payload")
        session_zid = _validate_http_session_zid(session_zid, field_name="session_zid")
        opt_zid = _validate_optional_http_zid(body.get('zid'))
        if require_selected_field:
            if 'selected_row_ids' not in body:
                raise StructuredError(ErrorCode.MISSING_FIELD, "Missing required payload field: 'selected_row_ids'")
            req_zid = generate_server_zid(self.server)
            trace_id = None
        else:
            req_zid = opt_zid or session_zid
            trace_id = f"{session_zid}:export:selection"
        selected_rows = body.get('selected_row_ids')
        if selected_rows is None:
            selected_rows = body.get('row_ids')
        return {
            "session_zid": session_zid,
            "selected_row_ids": selected_rows,
            "req_zid": req_zid,
            "trace_id": trace_id,
            "language": _validate_optional_http_language(body.get('language')),
        }

    @staticmethod
    def _parse_optional_overview_flag(raw: Any) -> bool:
        try:
            return bundle_contracts.parse_optional_bool_flag(raw, field_name="overview", default=False)
        except bundle_contracts.BundleContractError as exc:
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, str(exc)) from exc

    def _handle_export_request(self, method: str, path: str, *, require_selected_field: bool):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)
        params = self._parse_export_request(body, require_selected_field)
        overview_flag = self._parse_optional_overview_flag(body.get('overview'))
        manifest, source = self._session_rendered_manifest(params["session_zid"], params["language"])
        res = core_export(
            tsv_path_or_session=params["session_zid"],
            selected_row_ids=params["selected_row_ids"],
            config=operation_configuration(self.server.config),
            resolved_paths=self.server.resolved_paths,
            fingerprint=body.get('fingerprint'),
            zid=params["req_zid"],
            language=params["language"],
            trace_id=params["trace_id"],
            target_coordinates=body.get('target_coordinates'),
            token_orders=body.get('token_orders'),
            visual_indices=body.get('visual_indices'),
            rendered_manifest=manifest,
            rendered_source=source,
            rendered_selectors=True,
            overview=overview_flag,
            allow_path=False,
        )
        self._send_json(200, res)

    def _resolve_render_flow_fn(self):
        ctrl_mod = sys.modules.get('kardenwort_controller')
        http_mod = sys.modules.get('http_server')
        render_flow_fn = ctrl_mod.run_render_flow if (ctrl_mod and hasattr(ctrl_mod, 'run_render_flow')) else run_render_flow
        if http_mod and hasattr(http_mod, 'run_render_flow') and getattr(http_mod.run_render_flow, '__module__', None) != 'http_server':
            return http_mod.run_render_flow
        return render_flow_fn

    def _reject_query_token_param(self, qs: Optional[Dict[str, Any]] = None) -> None:
        if _has_query_token_param(getattr(self, 'path', ''), qs):
            raise StructuredError(ErrorCode.UNAUTHORIZED, "Query-parameter authentication tokens are not accepted")

    def _dispatch_route(self, method: str):
        self._validate_request_origin()
        EventDispatcher.get_instance().controller_owned = True
        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path
        self._parsed_path = path
        qs = urllib.parse.parse_qs(parsed_url.query)
        self._reject_query_token_param(qs)
        allowed_methods = _allowed_methods_for_path(path)
        if allowed_methods is not None and method not in allowed_methods:
            raise StructuredError(
                ErrorCode.METHOD_NOT_ALLOWED,
                f"Method {method} not allowed for {path}",
                details={"_allow": ", ".join(allowed_methods)},
            )
        resolved = resolve_route(path, qs)
        if resolved is None:
            raise StructuredError(ErrorCode.NOT_FOUND, f"Unknown API endpoint: {path}")
        return getattr(self, resolved.handler_name)(method, path, qs, resolved.match)

    def _route_health(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'GET':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        uptime = round(time.time() - getattr(self.server, 'start_time', time.time()), 2)
        services_status = {}
        supervisor_report = {}
        if hasattr(self.server, 'supervisor') and self.server.supervisor:
            if hasattr(self.server.supervisor, 'get_service_status'):
                services_status = self.server.supervisor.get_service_status()
            if hasattr(self.server.supervisor, 'get_status_report'):
                supervisor_report = self.server.supervisor.get_status_report()

        db_status = {}
        try:
            from kardenwort_db import KardenwortDB
            db = KardenwortDB(config=operation_configuration(self.server.config), resolved_paths=self.server.resolved_paths, read_only=True)
            db_status = _redact_health_db_status(db.get_status(), getattr(self, 'server', None))
        except Exception as e:
            secrets = _controller_error_secrets(getattr(self, 'server', None))
            db_status = {"ok": False, "error": _redact_unhandled_error(str(e), secrets)}

        ctrl_port = getattr(self.server, 'server_port', None)
        if ctrl_port is None:
            ctrl_port = self.server.server_address[1] if hasattr(self.server, 'server_address') else 18335

        # Extract argos warmup status from translation service if available
        argos_warmup = "unavailable"
        trans_svc = services_status.get("translation", {})
        if isinstance(trans_svc, dict) and trans_svc.get("argos"):
            argos_warmup = trans_svc["argos"]
        elif isinstance(trans_svc, dict) and trans_svc.get("healthy"):
            argos_warmup = "available"

        self._send_json(200, {
            "ok": True,
            "status": "running",
            "controller": {
                "port": ctrl_port,
                "uptime_seconds": uptime
            },
            "services": services_status,
            "models": {
                "argos": argos_warmup
            },
            "sidecars": supervisor_report,
            "database": db_status
        })
        return

    def _route_events(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'GET':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        self._authenticate_token(require_configured=True)
        stream_id_raw = (qs.get('stream_id', [''])[0] or '').strip()
        if not stream_id_raw:
            zid = qs.get('session', [''])[0] or qs.get('zid', [''])[0]
            if not zid:
                raise StructuredError(ErrorCode.MISSING_FIELD, "Missing required 'session' or 'zid' query parameter for SSE stream")
            self._handle_sse_events(zid)
            return
        stream_id = _validate_sse_id(stream_id_raw, 'stream_id')
        sessions_param = (qs.get('sessions', [''])[0] or '').strip()
        if sessions_param:
            raw_zids = [part.strip() for part in sessions_param.split(',') if part.strip()]
        else:
            single_zid = (qs.get('session', [''])[0] or qs.get('zid', [''])[0] or '').strip()
            raw_zids = [single_zid] if single_zid else []
        if not raw_zids:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing required 'session', 'zid', or 'sessions' query parameter for SSE stream")
        zids = _parse_sse_session_list(raw_zids)
        self._handle_multiplexed_sse_events(stream_id, zids)
        return

    def _route_events_subscriptions(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)
        if 'stream_id' not in body:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing required 'stream_id' in payload")
        stream_id = _validate_sse_id(body.get('stream_id'), 'stream_id')
        if 'sessions' not in body:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing required 'sessions' in payload")
        sessions = _parse_sse_session_list(body.get('sessions'))
        updated = self._event_dispatcher().update_stream_sessions(stream_id, sessions)
        if not updated:
            raise StructuredError(ErrorCode.NOT_FOUND, f"Unknown SSE stream_id: {stream_id}")
        self._send_json(200, {"ok": True, "stream_id": stream_id, "sessions": sessions})
        return

    def _route_session_create(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._require_credential_admission(method, body_data=body, allow_browser_nav=False)
        text, language, target_lang, req_zid = _parse_session_create_body(body)

        res = self.server.arbiter.create_session(
            text=text,
            language=language,
            target_lang=target_lang,
            text_mode=body.get('text_mode', 'single'),
            sections=body.get('sections'),
            theme=body.get('theme'),
            zid=req_zid,
            bypass_lang_check=body.get('bypass_lang_check', False)
        )
        self._send_json(200, res, credential_bearing=True)
        return

    def _route_internal_selection(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, 'Selection query requires POST')
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)
        if not isinstance(body, dict):
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, 'Selection query requires an object')
        session_zid = body.get('session_zid')
        try:
            session_zid = bundle_contracts.validate_parent_session_zid(session_zid)
        except bundle_contracts.BundleContractError as exc:
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, 'Selection query requires a session') from exc
        membership = {}
        if not body.get('close'):
            adapter = getattr(self.server.arbiter, 'storage_adapter', None) or get_storage_adapter(
                operation_configuration(self.server.config), self.server.resolved_paths, read_only=True)
            membership = adapter.get_shared_selection(session_zid)
        events = []
        client_id = body.get('client_id')
        if client_id:
            events = EventDispatcher.get_instance().poll_events(
                session_zid, str(client_id), accept=body.get('accept_updates', True), close=body.get('close', False))
        result = {'ok': True, 'shared_selection': membership, 'events': events}
        if body.get('recover') and not body.get('close'):
            result['snapshot'] = committed_recovery_snapshot(self.server.arbiter, session_zid)
        self._send_json(200, result)
        return

    def _route_internal_stage(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, 'Stage ingress requires POST')
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)
        session_zid = body.get('session_zid')
        event = body.get('event')
        if not session_zid or not isinstance(event, dict):
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, 'Stage ingress requires a session and event')
        if event.get('session_zid', session_zid) != session_zid:
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, 'Stage session identity mismatch')
        self.server.arbiter.emit_event(session_zid, event)
        self._send_json(200, {'ok': True})
        return

    @staticmethod
    def _parse_session_save_body(
        body: Dict[str, Any],
    ) -> Tuple[str, List[Dict[str, Any]], Optional[str], Optional[str], Optional[str], Optional[int]]:
        session_zid = body.get('session_zid')
        if not session_zid:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing 'session_zid' in payload")
        session_zid = _validate_http_session_zid(session_zid, field_name="session_zid")
        req_zid = _validate_optional_http_zid(body.get('zid'))
        language = _validate_optional_http_language(body.get('language'))
        deltas = body.get('deltas', [])
        if not isinstance(deltas, list) or any(not isinstance(item, dict) for item in deltas):
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Field 'deltas' must be a list of delta objects")
        try:
            client_id, client_save_seq = bundle_contracts.parse_optional_client_save_ordering(
                body.get('client_id'), body.get('client_save_seq')
            )
        except bundle_contracts.BundleContractError as exc:
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, str(exc)) from exc
        return session_zid, deltas, req_zid, language, client_id, client_save_seq

    def _route_session_save(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)

        session_zid, deltas, req_zid, language, client_id, client_save_seq = self._parse_session_save_body(body)
        params = dict(
            session_zid=session_zid,
            deltas=deltas,
            fingerprint=body.get('fingerprint'),
            language=language,
            zid=req_zid,
            client_id=client_id,
            client_save_seq=client_save_seq,
        )
        try:
            if 'save_request_id' in body or path == '/session/save-receipt':
                receipt = SaveReceipt.from_snapshot(body.get('save_request_id'), session_zid, deltas,
                                                    params['fingerprint'], params['language'])
                if path == '/session/save-receipt':
                    self._send_json(200, self.server.arbiter.resolve_save_receipt(receipt))
                    return
                params['receipt'] = receipt
            res = self.server.arbiter.save_session(**params)
        except SaveReceiptError as exc:
            raise StructuredError(ErrorCode.ROW_STALE, str(exc)) from exc
        self._send_json(200, res)
        return

    def _route_session_retext(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)

        session_zid, language, req_zid = _parse_retext_body(body)

        params = dict(session_zid=session_zid, language=language,
                      text_mode=body.get('text_mode', 'single'), zid=req_zid)
        if 'retext_request_id' in body:
            params['request_id'] = validated_retext_request_id(body['retext_request_id'])
        res = self.server.arbiter.retext_session(**params)
        self._send_json(200, res)
        return

    def _route_session_reword(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)

        session_zid, language = _parse_reword_body_identity(body)
        selected_rows = body.get('row_ids') if 'row_ids' in body else body.get('selected_rows')
        token_orders = body.get('token_orders')
        target_coordinates = body.get('target_coordinates')
        visual_indices = body.get('visual_indices')

        request_zid = generate_unique_zid()
        try:
            res = self.server.arbiter.reword_session(
                session_zid=session_zid,
                selected_rows=selected_rows,
                prompt=body.get('prompt'),
                language=language,
                zid=request_zid,
                token_orders=token_orders,
                target_coordinates=target_coordinates,
                visual_indices=visual_indices,
                sentence_idx=body.get('sentence_idx'),
            )
        except StructuredError as error:
            resolved = getattr(self.server, 'resolved_paths', None)
            base_dir = resolved.get('base_dir') if isinstance(resolved, dict) else None
            secrets = _reword_secrets(self.server.config, base_dir=base_dir)
            message = provider_diagnostics.safe_message(error.message, 'Re-word request failed', secrets)
            details = dict(error.details)
            details['trace_id'] = provider_diagnostics.safe_trace(details.get('trace_id'), request_zid + ':reword', secrets)
            raise StructuredError(error.error_code, message, details) from error
        if res.get('outcome') == 'skipped':
            res = dict(res, status='skipped')
        self._send_json(200, res)
        return

    def _route_session_retry(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)

        session_zid, req_zid, language, target_lang, trace_id = _parse_retry_body_identity(body)

        row_ids = _parse_retry_row_ids(body.get('row_ids', body.get('selected_rows')))
        token_orders = body.get('token_orders')

        res = self.server.arbiter.retry_session_rows(
            session_zid=session_zid,
            row_ids=row_ids,
            language=language,
            target_lang=target_lang,
            zid=req_zid,
            trace_id=trace_id,
            token_orders=token_orders,
            target_coordinates=body.get('target_coordinates'),
        )
        self._send_json(200, res)
        return

    def _route_session_export(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        self._handle_export_request(method, path, require_selected_field=False)
        return

    def _route_progressive_enqueue(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)

        from kardenwort_desk import progressive_storage_owner
        if 'storage_owner' in body and body['storage_owner'] != progressive_storage_owner(operation_configuration(self.server.config), self.server.resolved_paths):
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, 'Progressive storage owner differs from controller')

        session_zid, language, target_lang, req_zid, trace_id = _parse_progressive_enqueue_body(body)

        res = self.server.arbiter.enqueue_progressive_translation(
            session_zid=session_zid,
            language=language,
            target_lang=target_lang,
            text_mode=body.get('text_mode', 'single'),
            prompt_name=body.get('prompt', ''),
            skip_intellifiller=body.get('skip_intellifiller', False),
            zid=req_zid,
            trace_id=trace_id,
        )
        self._send_json(200, res)
        return

    def _route_queue_status(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'GET':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        if _has_query_token_param(getattr(self, 'path', ''), qs):
            raise StructuredError(ErrorCode.UNAUTHORIZED, "Query-parameter authentication tokens are not accepted")
        is_authed = True
        try:
            self._authenticate_token(require_configured=True)
        except StructuredError:
            is_authed = False
        res = self.server.arbiter.get_queue_status()
        if not is_authed and isinstance(res, dict):
            res = {k: v for k, v in res.items() if k != 'active_progressive_sessions'}
        self._send_json(200, res)
        return

    def _route_worker_status(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        worker_status_match = match
        if method != 'GET':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        self._authenticate_token(require_configured=True)
        target_zid = worker_status_match.group(1)
        from kardenwort_db import KardenwortDB
        db = KardenwortDB(config=operation_configuration(self.server.config), resolved_paths=self.server.resolved_paths, read_only=True)
        status_dict = db.get_worker_status(target_zid)
        self._send_json(200, status_dict)
        return

    def _route_session_status(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'GET':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        self._authenticate_token(require_configured=True)
        zid = _parse_session_status_zid(qs)
        if qs.get('committed') == ['1']:
            self._send_json(200, committed_recovery_snapshot(self.server.arbiter, zid, client_id=_optional_qs_client_id(qs)))
            return

        mapping_path = None
        if self.server.resolved_paths and "anki_mapping_file" in self.server.resolved_paths:
            mapping_path = Path(self.server.resolved_paths["anki_mapping_file"])
        elif operation_configuration(self.server.config) and hasattr(operation_configuration(self.server.config), "get"):
            raw_mp = operation_configuration(self.server.config).get(SEC_SETTINGS, "anki_mapping_file", fallback="./anki-mapping.ini")
            mapping_path = Path(raw_mp)
        mapping = _load_controller_mapping(mapping_path) if mapping_path and mapping_path.exists() else None

        safe_sess = None
        if hasattr(self.server, 'arbiter') and self.server.arbiter:
            with self.server.arbiter._lock:
                sess = self.server.arbiter.sessions.get(zid)
                if sess is not None:
                    safe_sess = {k: v for k, v in sess.items() if k != "lock"}
                    if isinstance(safe_sess.get("headers"), list):
                        safe_sess["headers"] = list(safe_sess["headers"])
                    if isinstance(safe_sess.get("data_rows"), list):
                        safe_sess["data_rows"] = [list(r) for r in safe_sess["data_rows"]]
                    if isinstance(safe_sess.get("row_provenances"), dict):
                        safe_sess["row_provenances"] = dict(safe_sess["row_provenances"])
                    if isinstance(safe_sess.get("sentences"), list):
                        safe_sess["sentences"] = [dict(s) if isinstance(s, dict) else s for s in safe_sess["sentences"]]
        if safe_sess is not None:
            headers = safe_sess.get("headers", [])
            data_rows = safe_sess.get("data_rows", [])
            sess_lang = safe_sess.get("language") or safe_sess.get("lang") or "en"
            role_fields = get_role_fields(mapping, headers) if mapping else {}
            sess_row_provs = safe_sess.get("row_provenances")
            if sess_row_provs is None:
                sess_row_provs = {}
            storage_adapter = getattr(self.server.arbiter, 'storage_adapter', None) or get_storage_adapter(
                operation_configuration(self.server.config), self.server.resolved_paths, read_only=True)
            safe_sess["rows"] = format_storage_update_rows(storage_adapter, zid, data_rows, headers,
                role_fields, sess_row_provs)
            safe_sess["row_provenances"] = sess_row_provs
            safe_sess["rowProvenances"] = sess_row_provs
            # Cold-cache status fallback: read missing SQLite sentence fields from one read-only snapshot.
            warm_db_sents = None
            need_warm_sents = (
                (not safe_sess.get("text_provenance") and not safe_sess.get("textProvenance"))
                or (("translatedText" not in safe_sess or not safe_sess["translatedText"]) and not safe_sess.get("sentence_translation"))
                or ("sentences" not in safe_sess or not safe_sess["sentences"])
            )
            if need_warm_sents and getattr(storage_adapter, 'backend_name', '') == 'sqlite' and hasattr(storage_adapter, 'db'):
                warm_db_sents = _load_warm_cache_db_sentences(storage_adapter, zid)
            if not safe_sess.get("text_provenance") and not safe_sess.get("textProvenance") and warm_db_sents:
                eff_prov = next((s.get("text_provenance") for s in warm_db_sents if s.get("text_provenance")), None)
                if eff_prov:
                    safe_sess["text_provenance"] = eff_prov
                    safe_sess["textProvenance"] = eff_prov

            if safe_sess.get("text_provenance"):
                safe_sess["textProvenance"] = safe_sess["text_provenance"]
            elif safe_sess.get("textProvenance"):
                safe_sess["text_provenance"] = safe_sess["textProvenance"]
            else:
                safe_sess["text_provenance"] = None
                safe_sess["textProvenance"] = None
            if "translatedText" not in safe_sess or not safe_sess["translatedText"]:
                st = safe_sess.get("sentence_translation")
                if st:
                    safe_sess["translatedText"] = format_translated_html(
                        st,
                        text_mode=safe_sess.get("text_mode", "single"),
                        text=safe_sess.get("text", ""),
                        config=operation_configuration(self.server.config),
                    )
                else:
                    if warm_db_sents:
                        s_srcs, s_dests = pair_sentence_records(warm_db_sents)
                        if s_dests:
                            st_mode = "multi" if len(s_dests) >= 2 else safe_sess.get("text_mode", "single")
                            st_text = "\n".join(s_srcs) if len(s_srcs) >= 2 else (safe_sess.get("text", "") or " ".join(s_srcs))
                            safe_sess["translatedText"] = format_translated_html(
                                s_dests,
                                text_mode=st_mode,
                                text=st_text,
                                config=operation_configuration(self.server.config),
                            )
                    if not safe_sess.get("translatedText"):
                        safe_sess["translatedText"] = ""

            is_busy = False
            if hasattr(self.server, 'arbiter') and self.server.arbiter:
                eq = getattr(self.server.arbiter, 'enrichment_queue', None)
                if eq and hasattr(eq, '_active_progressive_sessions'):
                    with eq._lock:
                        if zid in eq._active_progressive_sessions:
                            is_busy = True
            safe_sess["ok"] = True
            safe_sess["zid"] = zid
            safe_sess["session_zid"] = zid
            safe_sess["is_finished"] = not is_busy
            safe_sess["stage"] = "translating" if is_busy else "finished"

            stored_provs = get_session_active_providers(zid, config=operation_configuration(self.server.config), resolved_paths=self.server.resolved_paths) if 'get_session_active_providers' in globals() else {}
            active_text_p = safe_sess.get("active_text_provider") or stored_provs.get("active_text_provider")
            active_lemma_p = safe_sess.get("active_lemma_provider") or stored_provs.get("active_lemma_provider")
            active_p = safe_sess.get("active_provider") or stored_provs.get("active_provider")

            if not active_text_p:
                tp = safe_sess.get("text_provenance") or safe_sess.get("textProvenance")
                if tp and str(tp).startswith("live:"):
                    active_text_p = str(tp)[5:].strip().lower()
            if not active_lemma_p:
                for rp in sess_row_provs.values():
                    if rp and str(rp).startswith("live:"):
                        active_lemma_p = str(rp)[5:].strip().lower()
                        break
            if not active_p:
                active_p = active_lemma_p or active_text_p

            safe_sess["active_text_provider"] = active_text_p
            safe_sess["active_lemma_provider"] = active_lemma_p
            safe_sess["active_provider"] = active_p
            safe_sess["status"] = {
                "is_finished": not is_busy,
                "stage": "translating" if is_busy else "finished",
                "active_provider": active_p,
                "active_text_provider": active_text_p,
                "active_lemma_provider": active_lemma_p,
            }

            if "sentences" not in safe_sess or not safe_sess["sentences"]:
                s_list = []
                if warm_db_sents:
                    for s in sorted(warm_db_sents, key=lambda x: x.get("sentence_index", 1)):
                        s_list.append({
                            "sentence_index": s.get("sentence_index", 1),
                            "sentence_source": str(s.get("sentence_source") or "").strip(),
                            "sentence_destination": str(s.get("sentence_destination") or "").strip(),
                        })
                if not s_list:
                    st = safe_sess.get("sentence_translation")
                    if isinstance(st, dict):
                        for s_idx_raw, trans_val in sorted(st.items(), key=lambda x: int(x[0]) if (isinstance(x[0], int) or str(x[0]).isdigit()) else 1):
                            s_idx = (int(s_idx_raw) + 1) if (isinstance(s_idx_raw, int) or str(s_idx_raw).isdigit()) else 1
                            s_list.append({
                                "sentence_index": s_idx,
                                "sentence_source": "",
                                "sentence_destination": str(trans_val).strip() if trans_val else "",
                            })
                safe_sess["sentences"] = s_list

            safe_sess["retext_seq"] = (
                self.server.arbiter.get_retext_seq(zid)
                if hasattr(self.server, 'arbiter') and hasattr(self.server.arbiter, 'get_retext_seq')
                else 0
            )
            _attach_work_evidence(safe_sess, self.server.arbiter, zid)
            self._send_json(200, safe_sess)
            return

        # Fallback: check persistent storage (SQLite single read-only snapshot or TSV)
        results_dir = resolve_results_dir(self.server.resolved_paths, operation_configuration(self.server.config))
        storage_adapter = get_storage_adapter(operation_configuration(self.server.config), self.server.resolved_paths, read_only=True)
        is_sqlite = (getattr(storage_adapter, 'backend_name', '') == 'sqlite')

        tsv_path = (
            find_working_tsv(results_dir, zid, storage_adapter=storage_adapter)
            if results_dir and not is_sqlite
            else None
        )
        session_found = False
        is_busy = False
        restored = None

        if is_sqlite and hasattr(storage_adapter, 'db'):
            try:
                with storage_adapter.db.get_connection(read_only=True) as ro_conn:
                    restored = storage_adapter.restore_session(zid, results_dir=results_dir, connection=ro_conn)
                if restored:
                    session_found = True
            except (sqlite3.Error, QueryExecutionError) as db_err:
                raise StructuredError(ErrorCode.CONFIGURATION_ERROR, f"SQLite storage unavailable: {db_err}") from db_err
            except OSError as io_err:
                raise StructuredError(ErrorCode.CONFIGURATION_ERROR, f"Storage I/O unavailable: {io_err}") from io_err
            except StructuredError as struct_err:
                if struct_err.error_code == ErrorCode.NOT_FOUND:
                    session_found = False
                else:
                    raise
        elif tsv_path and tsv_path.exists():
            is_busy = check_coordination_busy(tsv_path)
            session_found, restored = _restore_tsv_session_for_status(
                storage_adapter, zid, results_dir, tsv_path
            )
        else:
            try:
                restored = storage_adapter.restore_session(zid, results_dir=results_dir)
                if restored:
                    session_found = True
                    if not is_sqlite:
                        is_busy = _is_contained_session_lock_busy(results_dir, zid)
            except (sqlite3.Error, QueryExecutionError) as db_err:
                raise StructuredError(ErrorCode.CONFIGURATION_ERROR, f"SQLite storage unavailable: {db_err}") from db_err
            except FileNotFoundError:
                session_found = False
            except (OSError, UnicodeDecodeError) as io_err:
                raise StructuredError(ErrorCode.CONFIGURATION_ERROR, f"Storage I/O unavailable: {io_err}") from io_err
            except StructuredError as struct_err:
                if struct_err.error_code == ErrorCode.NOT_FOUND:
                    session_found = False
                else:
                    raise

        if not session_found:
            raise StructuredError(ErrorCode.NOT_FOUND, f"Session '{zid}' not active in arbiter memory or persistent storage")

        # Extract headers, data_rows, and translatedText from the single restored snapshot
        headers = []
        data_rows = []
        sentence_translation = ""
        source_text = ""
        text_mode = "single"
        sess_lang = "en"

        if restored:
            headers, data_rows = reword.restored_manifest_rows(restored)
            source_text = restored.get("source_text", "")
            sentence_translation = restored.get("sentence_translation", "")
            sess_lang = restored.get("source_language") or restored.get("language") or restored.get("lang") or "en"
            if restored.get("session") and isinstance(restored["session"], dict):
                text_mode = restored["session"].get("text_mode", "single")
                if not sess_lang:
                    sess_lang = restored["session"].get("source_language") or restored["session"].get("language") or "en"

        # If sentence_translation not found directly, try extracting from TSV columns or snapshot sentences
        role_fields = get_role_fields(mapping, headers) if mapping else {}
        is_single_para = (text_mode == 'single' and '\n' not in (source_text or '').strip() and '\r' not in (source_text or '').strip())
        joiner = " " if is_single_para else "\n"
        if is_single_para and sentence_translation:
            sentence_translation = " ".join([p.strip() for p in re.split(r'[\r\n]+', sentence_translation) if p.strip()])
        if not sentence_translation and data_rows and headers:
            col_sent_dest = headers.index(role_fields['sentence_destination']) if 'sentence_destination' in role_fields and role_fields['sentence_destination'] in headers else -1
            col_sent_idx = headers.index(role_fields['sentence_index']) if 'sentence_index' in role_fields and role_fields['sentence_index'] in headers else (headers.index('SentenceSourceIndex') if 'SentenceSourceIndex' in headers else -1)
            if col_sent_dest != -1:
                seen_idx = set()
                sent_trans_list = []
                for r in data_rows:
                    if len(r) > col_sent_dest and r[col_sent_dest].strip():
                        idx = r[col_sent_idx] if col_sent_idx != -1 and len(r) > col_sent_idx else len(sent_trans_list)
                        if idx not in seen_idx:
                            seen_idx.add(idx)
                            sent_trans_list.append(r[col_sent_dest].strip())
                if sent_trans_list:
                    sentence_translation = joiner.join(sent_trans_list)

        sentences_list = []
        snapshot_sents = (restored or {}).get("sentences") or []
        if is_sqlite and snapshot_sents:
            for s in sorted(snapshot_sents, key=lambda x: x.get("sentence_index", 1)):
                s_dest = s.get("sentence_destination")
                s_src = s.get("sentence_source")
                entry = {
                    "sentence_index": s.get("sentence_index", 1),
                    "sentence_source": str(s_src).strip() if s_src else "",
                    "sentence_destination": str(s_dest).strip() if s_dest else "",
                }
                if s.get("text_provenance"):
                    entry["text_provenance"] = s.get("text_provenance")
                sentences_list.append(entry)
            if not sentence_translation:
                clean_translations = [s["sentence_destination"] for s in sentences_list if s["sentence_destination"]]
                if clean_translations:
                    sentence_translation = joiner.join(clean_translations)

        if is_sqlite:
            sess_row = (restored or {}).get("session") or {}
            worker_state = sess_row.get("worker_status") if isinstance(sess_row, dict) else None
            is_busy = worker_state in ('queued', 'running')

        # Semantic completion check: if untranslated lemmas remain and session is recent or locked.
        # Use 1800s (30 min) recency window - Argos can take many minutes for large texts.
        is_recent = False
        try:
            if len(zid) >= 14 and zid[:14].isdigit():
                yr, mo, dy = int(zid[0:4]), int(zid[4:6]), int(zid[6:8])
                hr, mn, sc = int(zid[8:10]), int(zid[10:12]), int(zid[12:14])
                dt = datetime(yr, mo, dy, hr, mn, min(sc, 59)) + timedelta(seconds=max(0, sc - 59))
                now = datetime.now()
                age_sec = (now - dt).total_seconds()
                if abs(age_sec) <= 1800:
                    is_recent = True
        except (ValueError, TypeError, OverflowError) as ts_err:
            logger.debug("Invalid ZID timestamp while evaluating recency (%s): %s", zid, ts_err)
        # If the progressive worker is still actively registered, the session is busy
        # regardless of age. This prevents premature Retry badges during slow Argos runs.
        if not is_busy and hasattr(self.server, 'arbiter') and self.server.arbiter:
            eq = getattr(self.server.arbiter, 'enrichment_queue', None)
            if eq and hasattr(eq, '_active_progressive_sessions'):
                with eq._lock:
                    if zid in eq._active_progressive_sessions:
                        is_busy = True

        has_untranslated_lemmas = False
        if data_rows and headers:
            col_lemma = headers.index(role_fields['lemma']) if 'lemma' in role_fields and role_fields['lemma'] in headers else (headers.index('WordSource') if 'WordSource' in headers else -1)
            col_word_dest = headers.index(role_fields['word_translation']) if 'word_translation' in role_fields and role_fields['word_translation'] in headers else (headers.index('WordDestination') if 'WordDestination' in headers else -1)
            if col_lemma != -1 and col_word_dest != -1:
                for r in data_rows:
                    if len(r) > col_lemma and r[col_lemma].strip():
                        dest_val = r[col_word_dest].strip() if len(r) > col_word_dest else ""
                        if is_unfinished_translation(dest_val):
                            has_untranslated_lemmas = True
                            break

        session_is_busy = is_busy or (has_untranslated_lemmas and is_recent)

        fallback_row_provs = _build_sqlite_fallback_row_provenances(restored) if is_sqlite else {}

        if is_sqlite:
            snapshot_meta = restored_occurrence_metadata(restored or {}) if ('TokenOrder' in headers and role_fields.get('sentence_index', 'SentenceSourceIndex') in headers) else {}
            rows_dict = format_update_rows_dict(data_rows, headers, role_fields, row_provenances=fallback_row_provs, **snapshot_meta)
        else:
            rows_dict = format_storage_update_rows(storage_adapter, zid, data_rows, headers, role_fields, fallback_row_provs)

        if len(sentences_list) >= 2:
            s_srcs, s_dests = pair_sentence_records(sentences_list)
            eff_status_mode = "multi" if len(s_dests) >= 2 else text_mode
            eff_status_text = "\n".join(s_srcs) if len(s_srcs) >= 2 else (source_text or " ".join(s_srcs))
            translated_html = format_translated_html(
                s_dests,
                text_mode=eff_status_mode,
                text=eff_status_text,
                config=operation_configuration(self.server.config)
            ) if s_dests else ""
        else:
            translated_html = format_translated_html(
                sentence_translation,
                text_mode=text_mode,
                text=source_text,
                config=operation_configuration(self.server.config)
            ) if sentence_translation else ""

        eff_text_prov = None
        if is_sqlite and snapshot_sents:
            eff_text_prov = next((s.get("text_provenance") for s in snapshot_sents if s.get("text_provenance")), None)

        stored_provs = get_session_active_providers(zid, config=operation_configuration(self.server.config), resolved_paths=self.server.resolved_paths) if 'get_session_active_providers' in globals() else {}
        active_text_p = stored_provs.get("active_text_provider")
        active_lemma_p = stored_provs.get("active_lemma_provider")
        active_p = stored_provs.get("active_provider")

        if not active_text_p and eff_text_prov and str(eff_text_prov).startswith("live:"):
            active_text_p = str(eff_text_prov)[5:].strip().lower()
        if not active_lemma_p:
            for rp in fallback_row_provs.values():
                if rp and str(rp).startswith("live:"):
                    active_lemma_p = str(rp)[5:].strip().lower()
                    break
        if not active_p:
            active_p = active_lemma_p or active_text_p

        status_payload = {
            "ok": True,
            "zid": zid,
            "session_zid": zid,
            "is_finished": not session_is_busy,
            "stage": "translating" if session_is_busy else "finished",
            "active_provider": active_p,
            "active_text_provider": active_text_p,
            "active_lemma_provider": active_lemma_p,
            "status": {
                "is_finished": not session_is_busy,
                "stage": "translating" if session_is_busy else "finished",
                "active_provider": active_p,
                "active_text_provider": active_text_p,
                "active_lemma_provider": active_lemma_p,
            },
            "rows": rows_dict,
            "row_provenances": fallback_row_provs,
            "rowProvenances": fallback_row_provs,
            "text_provenance": eff_text_prov,
            "textProvenance": eff_text_prov,
            "translatedText": translated_html,
            "sentences": sentences_list,
            "retext_seq": (
                self.server.arbiter.get_retext_seq(zid)
                if hasattr(self.server, 'arbiter') and hasattr(self.server.arbiter, 'get_retext_seq')
                else 0
            ),
        }
        _attach_work_evidence(status_payload, self.server.arbiter, zid, restored)
        self._send_json(200, status_payload)
        return

    def _route_api_render(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        render_flow_fn = self._resolve_render_flow_fn()
        if method not in ('GET', 'POST'):
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")

        body = self._read_json_body() if method == 'POST' else {}
        server_api_key = self._require_credential_admission(
            method, body_data=body, allow_browser_nav=False
        )
        response_mode = _parse_render_response_mode(body, qs)

        session_zid, language, tsv_path = _parse_render_identity(
            body, qs, self.server.resolved_paths, operation_configuration(self.server.config)
        )
        text = body.get('text') or qs.get('text', [None])[0]
        text_mode = body.get('text_mode') or body.get('text-mode') or qs.get('text_mode', ['single'])[0]
        theme = body.get('theme') or qs.get('theme', [operation_configuration(self.server.config).get('ui', 'theme', fallback='dark')])[0]
        zoom = body.get('zoom') or qs.get('zoom', [operation_configuration(self.server.config).get('rendering', 'default_zoom', fallback='100')])[0]
        seq_num = body.get('seq_num') if 'seq_num' in body else (body.get('seq-num') if 'seq-num' in body else qs.get('seq_num', [None])[0])
        split_gap = body.get('split_gap_limit') if 'split_gap_limit' in body else (body.get('split-gap-limit') if 'split-gap-limit' in body else qs.get('split_gap_limit', [None])[0])
        parsed_seq_num = _parse_strict_int(seq_num, 'seq_num', min_value=1, allow_str=True) if (seq_num is not None and str(seq_num).strip() != '') else None
        parsed_split_gap = _parse_strict_int(split_gap, 'split_gap_limit', min_value=0, allow_str=True) if (split_gap is not None and str(split_gap).strip() != '') else None
        raw_bypass = body.get('bypass_lang_check')
        if raw_bypass is None:
            raw_bypass = body.get('bypass-lang-check')
        if raw_bypass is None:
            raw_bypass = body.get('force_language')
        if raw_bypass is None:
            raw_bypass = body.get('force-language')

        if raw_bypass is not None:
            if isinstance(raw_bypass, bool):
                bypass_lang_check = raw_bypass
            elif isinstance(raw_bypass, (int, float)):
                bypass_lang_check = bool(raw_bypass)
            elif isinstance(raw_bypass, str):
                bypass_lang_check = raw_bypass.strip().lower() in ('true', '1', 'yes')
            else:
                bypass_lang_check = bool(raw_bypass)
        else:
            bypass_lang_check = (
                qs.get('bypass-lang-check', ['false'])[0].lower() in ('true', '1', 'yes') or
                qs.get('bypass_lang_check', ['false'])[0].lower() in ('true', '1', 'yes') or
                qs.get('force-language', ['false'])[0].lower() in ('true', '1', 'yes') or
                qs.get('force_language', ['false'])[0].lower() in ('true', '1', 'yes')
            )

        if not language and not session_zid:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing required 'language' or 'session_zid'")

        html_result = ""
        child_args = []
        active_zid = session_zid or generate_unique_zid()

        if session_zid:
            adapter = get_storage_adapter(operation_configuration(self.server.config), self.server.resolved_paths)
            try:
                restored = adapter.restore_session(session_zid)
                source_text = restored.get("source_text", "")
                sess_lang = restored.get("source_language") or language or "en"
                t_mode = restored.get("text_mode") or text_mode or "single"
                slug = restored.get("slug") or restored.get("session", {}).get("slug", "") or (generate_slug(source_text) if source_text else "")
                resolved_tsv = (
                    Path(tsv_path)
                    if tsv_path
                    else _resolve_render_tsv_path(
                        adapter,
                        session_zid,
                        restored,
                        slug,
                        sess_lang,
                        self.server.resolved_paths,
                        operation_configuration(self.server.config),
                    )
                )

                render_out = render_flow_fn(
                    text=source_text,
                    language=sess_lang,
                    zid=session_zid,
                    text_mode=t_mode,
                    config=operation_configuration(self.server.config),
                    resolved_paths=self.server.resolved_paths,
                    zoom_level=str(zoom),
                    theme=theme,
                    tsv_path=resolved_tsv,
                    split_gap_limit=parsed_split_gap,
                    seq_num=parsed_seq_num,
                    trace_id=f"{session_zid}:render:init",
                    spawn_children=False,
                    return_children=True,
                    api_token=server_api_key,
                    server_enabled=True,
                )
                if isinstance(render_out, tuple):
                    html_result, child_args = render_out
                else:
                    html_result = render_out
                    child_args = getattr(render_out, 'children', [])
            except StructuredError as restore_err:
                if restore_err.error_code == ErrorCode.NOT_FOUND and text and language:
                    if not bypass_lang_check:
                        lang_res = verify_language(text, language, operation_configuration(self.server.config), bypass=False)
                        if not lang_res.is_match:
                            if lang_res.action in ("block", "prompt"):
                                _store_draft_session(
                                    active_zid,
                                    {
                                        "text": text,
                                        "language": language,
                                        "text_mode": text_mode,
                                        "theme": theme,
                                        "zoom": zoom,
                                        "tsv_path": tsv_path,
                                        "seq_num": seq_num,
                                        "mismatch_info": {
                                            "is_mismatch": True,
                                            "detected_language": lang_res.detected_lang,
                                            "expected_language": lang_res.expected_lang,
                                            "confidence": lang_res.confidence,
                                            "action": lang_res.action,
                                            "text": text,
                                            "session_zid": active_zid,
                                        },
                                    },
                                    config=operation_configuration(self.server.config),
                                )
                                raise StructuredError(
                                    ErrorCode.LANGUAGE_MISMATCH,
                                    lang_res.message,
                                    details={
                                        "detected_language": lang_res.detected_lang,
                                        "expected_language": lang_res.expected_lang,
                                        "confidence": lang_res.confidence,
                                        "action": lang_res.action,
                                        "session_zid": active_zid,
                                    }
                                )
                            elif lang_res.action == "warn":
                                logger.warning(lang_res.message)

                    render_out = render_flow_fn(
                        text=text,
                        language=language,
                        zid=active_zid,
                        text_mode=text_mode,
                        config=operation_configuration(self.server.config),
                        resolved_paths=self.server.resolved_paths,
                        zoom_level=str(zoom),
                        theme=theme,
                        tsv_path=Path(tsv_path) if tsv_path else None,
                        split_gap_limit=parsed_split_gap,
                        seq_num=parsed_seq_num,
                        trace_id=f"{active_zid}:render:init",
                        spawn_children=False,
                        return_children=True,
                        api_token=server_api_key,
                        server_enabled=True,
                    )
                    if isinstance(render_out, tuple):
                        html_result, child_args = render_out
                    else:
                        html_result = render_out
                        child_args = getattr(render_out, 'children', [])
                else:
                    raise
        elif text and language:
            if not bypass_lang_check:
                lang_res = verify_language(text, language, operation_configuration(self.server.config), bypass=False)
                if not lang_res.is_match:
                    if lang_res.action in ("block", "prompt"):
                        _store_draft_session(
                            active_zid,
                            {
                                "text": text,
                                "language": language,
                                "text_mode": text_mode,
                                "theme": theme,
                                "zoom": zoom,
                                "tsv_path": tsv_path,
                                "seq_num": seq_num,
                                "mismatch_info": {
                                    "is_mismatch": True,
                                    "detected_language": lang_res.detected_lang,
                                    "expected_language": lang_res.expected_lang,
                                    "confidence": lang_res.confidence,
                                    "action": lang_res.action,
                                    "text": text,
                                    "session_zid": active_zid,
                                },
                            },
                            config=operation_configuration(self.server.config),
                        )
                        raise StructuredError(
                            ErrorCode.LANGUAGE_MISMATCH,
                            lang_res.message,
                            details={
                                "detected_language": lang_res.detected_lang,
                                "expected_language": lang_res.expected_lang,
                                "confidence": lang_res.confidence,
                                "action": lang_res.action,
                                "session_zid": active_zid,
                            }
                        )
                    elif lang_res.action == "warn":
                        logger.warning(lang_res.message)

            render_out = render_flow_fn(
                text=text,
                language=language,
                zid=active_zid,
                text_mode=text_mode,
                config=operation_configuration(self.server.config),
                resolved_paths=self.server.resolved_paths,
                zoom_level=str(zoom),
                theme=theme,
                tsv_path=Path(tsv_path) if tsv_path else None,
                split_gap_limit=parsed_split_gap,
                seq_num=parsed_seq_num,
                trace_id=f"{active_zid}:render:init",
                spawn_children=False,
                return_children=True,
                api_token=server_api_key,
                server_enabled=True,
            )
            if isinstance(render_out, tuple):
                html_result, child_args = render_out
            else:
                html_result = render_out
                child_args = getattr(render_out, 'children', [])
        else:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing required 'text' or 'session_zid'")

        resolved_zid = _resolve_rendered_session_zid(html_result, active_zid)
        _remember_session_alias(active_zid, resolved_zid)
        response_payload = _build_render_response_payload(
            resolved_zid, html_result, child_args, response_mode
        )
        self._send_json(200, response_payload, credential_bearing=True)
        return

    def _route_verify_language(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'GET':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        admitted_token = self._require_credential_admission(
            method, allow_browser_nav=True
        )
        session_zid = qs.get('session_zid', [None])[0] or qs.get('zid', [None])[0]
        req_theme = qs.get('theme', [None])[0] or 'dark'
        with _DRAFT_SESSIONS_LOCK:
            draft = _DRAFT_SESSIONS.get(session_zid)
        mismatch_info = draft.get("mismatch_info") if draft else {
            "session_zid": session_zid,
            "is_mismatch": False,
        }
        html = render_verify_language_html(
            mismatch_info=mismatch_info,
            theme=req_theme,
            api_token=admitted_token,
            session_zid=session_zid or "",
        )
        self._send_credential_html(html)
        return

    def _route_lookup_or_session_render(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        render_flow_fn = self._resolve_render_flow_fn()
        if method != 'GET':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")

        session_zid = qs.get('session_zid', [None])[0] or qs.get('zid', [None])[0]
        project_id = qs.get('project_id', [None])[0] or qs.get('project', [None])[0]
        text = qs.get('text', [None])[0]
        language = qs.get('language', [None])[0]

        # Effectful text-to-new-session lookup requires explicit configured-key auth;
        # passive browser navigation must never authorize creation/translation effects.
        is_effectful_text_get = bool(not project_id and not session_zid and text)
        is_gd_website_frame = self._is_goldendict_website_lookup(path, method, qs)
        admitted_token = self._require_credential_admission(
            method,
            allow_browser_nav=not is_effectful_text_get,
            allow_goldendict_iframe=is_gd_website_frame,
        )
        frame_ancestors = self._GOLDENDICT_FRAME_ANCESTORS if is_gd_website_frame else "'none'"
        session_zid, language, req_target_lang, default_target_lang = _validate_lookup_query_params(
            session_zid, language, qs.get('target-lang', [None])[0]
        )

        if project_id:
            pid_int = _parse_strict_int(project_id, 'project_id', min_value=1, allow_str=True)
            req_zid = f"project_{pid_int}"
            synthesized = _synthesize_project_strict(
                project_id=pid_int,
                config=operation_configuration(self.server.config),
                resolved_paths=self.server.resolved_paths,
                language=language,
                req_zid=req_zid,
            )

            source_text = synthesized.get("source_text", "")
            sess_lang = synthesized.get("source_language") or language or "en"
            target_lang = synthesized.get("target_language") or default_target_lang
            data_rows = synthesized.get("data_rows", [])
            headers = synthesized.get("headers", [])
            comments = synthesized.get("comments", [])
            sentence_translation = ""
            if synthesized.get("sentences"):
                is_single_para = ((synthesized.get("text_mode") or "single") == 'single' and '\n' not in (source_text or '').strip() and '\r' not in (source_text or '').strip())
                joiner = " " if is_single_para else "\n"
                sentence_translation = joiner.join([
                    (str(s.get("sentence_destination") or "").strip() or str(s.get("sentence_destination2") or "").strip() or str(s.get("sentence_source") or "").strip())
                    for s in synthesized["sentences"]
                ])
            fingerprint = compute_content_fingerprint(data_rows)
            req_theme = qs.get('theme', [None])[0]
            view_mode = qs.get('view', [None])[0]
            synth_zid = synthesized.get("session_zid") or req_zid
            # GoldenDict view mode.
            if view_mode == 'goldendict':
                goldendict = self._lookup_goldendict_options(theme=req_theme or 'dark')

                html = render_lookup_html(
                    text=source_text,
                    language=sess_lang,
                    target_lang=target_lang,
                    config=operation_configuration(self.server.config),
                    resolved_paths=self.server.resolved_paths,
                    zid=synth_zid,
                    goldendict=goldendict,
                    comments=comments,
                    headers=headers,
                    data_rows=data_rows,
                    sentence_translation=sentence_translation,
                    session_zid=synth_zid,
                    api_token="",
                    server_enabled=False,
                    fingerprint=fingerprint,
                    read_only_preview=True,
                )
            else:
                html = render_flow_fn(
                    text=source_text,
                    language=sess_lang,
                    zid=synth_zid,
                    text_mode="multi",
                    config=operation_configuration(self.server.config),
                    resolved_paths=self.server.resolved_paths,
                    theme=req_theme,
                    tsv_path=None,
                    api_token=admitted_token,
                    server_enabled=True,
                    read_only=True,
                    preloaded_bundle=dict(synthesized, fingerprint=fingerprint),
                    read_only_preview=True,
                    preview_project_id=pid_int,
                )
            self._send_credential_html(html, frame_ancestors=frame_ancestors)
            return

        if session_zid:
            adapter = get_storage_adapter(operation_configuration(self.server.config), self.server.resolved_paths, read_only=True)
            if getattr(adapter, 'backend_name', '') == 'sqlite' and not adapter.db.db_path.exists():
                raise StructuredError(ErrorCode.CONFIGURATION_ERROR, f"SQLite storage database is unavailable: {adapter.db.db_path}")
            restored, not_found_err = _restore_session_strict(adapter, session_zid)
            if restored is None:
                aliased_zid = _lookup_session_alias(session_zid)
                if aliased_zid and aliased_zid != session_zid:
                    split_url = urllib.parse.urlsplit(self.path)
                    params = urllib.parse.parse_qsl(split_url.query, keep_blank_values=True)
                    rewritten = [
                        (k, aliased_zid if k in ('session_zid', 'zid') else v)
                        for k, v in params
                        if k.lower() not in ('token', 'api_token')
                    ]
                    location = urllib.parse.urlunsplit(('', '', split_url.path, urllib.parse.urlencode(rewritten), ''))
                    self.send_response(302)
                    self.send_header('Cache-Control', 'no-store')
                    self.send_header('Content-Security-Policy', "frame-ancestors 'none'")
                    self.send_header('Referrer-Policy', 'no-referrer')
                    self.send_header('Location', location)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                with _DRAFT_SESSIONS_LOCK:
                    draft = _DRAFT_SESSIONS.get(session_zid)
                if draft:
                    req_theme = qs.get('theme', [None])[0] or draft.get("theme", "dark")
                    seq_num = qs.get('seq_num', [None])[0] or qs.get('seq-num', [None])[0] or draft.get("seq_num")
                    parsed_draft_seq = (
                        _parse_strict_int(seq_num, 'seq_num', min_value=1, allow_str=True)
                        if seq_num is not None and str(seq_num).strip() != ''
                        else None
                    )
                    html = render_flow_fn(
                        text=draft.get("text", ""),
                        language=draft.get("language", language or "en"),
                        zid=session_zid,
                        text_mode=draft.get("text_mode", "single"),
                        config=operation_configuration(self.server.config),
                        resolved_paths=self.server.resolved_paths,
                        theme=req_theme,
                        seq_num=parsed_draft_seq,
                        mismatch_info=draft.get("mismatch_info"),
                        api_token=admitted_token,
                        server_enabled=True,
                        read_only=True,
                    )
                    self._send_credential_html(html, frame_ancestors=frame_ancestors)
                    return
                raise StructuredError(ErrorCode.NOT_FOUND, f"Session '{session_zid}' not found: {not_found_err}")

            source_text = restored.get("source_text", "")
            sess_lang = restored.get("source_language") or language or "en"
            target_lang = restored.get("target_language") or default_target_lang
            headers, data_rows = reword.restored_manifest_rows(restored)
            comments = restored.get("comments", [])
            sentence_translation = restored.get("sentence_translation", "")
            text_mode_val = restored.get("text_mode") or (restored.get("session") or {}).get("text_mode") or "single"
            is_single_para = (text_mode_val == 'single' and '\n' not in (source_text or '').strip() and '\r' not in (source_text or '').strip())
            joiner = " " if is_single_para else "\n"
            if not sentence_translation and restored.get("sentences"):
                sentence_translation = joiner.join([
                    (str(s.get("sentence_destination") or "").strip() or str(s.get("sentence_destination2") or "").strip())
                    for s in restored["sentences"]
                    if (str(s.get("sentence_destination") or "").strip() or str(s.get("sentence_destination2") or "").strip())
                ])
            elif is_single_para and sentence_translation:
                sentence_translation = " ".join([p.strip() for p in re.split(r'[\r\n]+', sentence_translation) if p.strip()])

            fingerprint = canonical_sqlite_fingerprint(restored)

            req_theme = qs.get('theme', [None])[0]
            view_mode = qs.get('view', [None])[0]
            slug = restored.get("slug") or restored.get("session", {}).get("slug", "") or (generate_slug(source_text) if source_text else "")
            text_mode = restored.get("text_mode") or "single"

            # GoldenDict view mode.
            if view_mode == 'goldendict':
                goldendict = self._lookup_goldendict_options(theme=req_theme or 'dark')

                html = render_lookup_html(
                    text=source_text,
                    language=sess_lang,
                    target_lang=target_lang,
                    config=operation_configuration(self.server.config),
                    resolved_paths=self.server.resolved_paths,
                    zid=session_zid,
                    goldendict=goldendict,
                    comments=comments,
                    headers=headers,
                    data_rows=data_rows,
                    sentence_translation=sentence_translation,
                    session_zid=session_zid,
                    api_token=admitted_token,
                    server_enabled=True,
                    fingerprint=fingerprint,
                )
            else:
                tsv_path = _resolve_render_tsv_path(
                    adapter,
                    session_zid,
                    restored,
                    slug,
                    sess_lang,
                    self.server.resolved_paths,
                    operation_configuration(self.server.config),
                )
                seq_num = qs.get('seq_num', [None])[0] or qs.get('seq-num', [None])[0]

                delivery_mode = "container"
                if hasattr(self.server, 'config') and operation_configuration(self.server.config) and operation_configuration(self.server.config).has_section("sentences_mode"):
                    raw_delivery = operation_configuration(self.server.config).get("sentences_mode", "delivery_mode", fallback=None)
                    if raw_delivery is not None:
                        del_val = raw_delivery.strip().lower()
                        delivery_mode = del_val if del_val in ("container", "multi_window") else "container"
                    else:
                        raw_wtm = operation_configuration(self.server.config).get("sentences_mode", "web_tab_mode", fallback="container").strip().lower()
                        delivery_mode = "multi_window" if raw_wtm == "tabs" else "container"

                has_multi_sentences = len(restored.get("sentences") or []) > 1
                if not has_multi_sentences and source_text:
                    sents_split = [s for s in re.split(r'[\r\n]+', source_text.strip()) if s.strip()]
                    if len(sents_split) > 1:
                        has_multi_sentences = True

                parsed_seq_num = (
                    _parse_strict_int(seq_num, 'seq_num', min_value=1, allow_str=True)
                    if (seq_num is not None and str(seq_num).strip() != '')
                    else None
                )
                if delivery_mode == "container" and has_multi_sentences and parsed_seq_num in (None, 1):
                    resolved_seq_num = 2
                else:
                    resolved_seq_num = parsed_seq_num

                html = render_flow_fn(
                    text=source_text,
                    language=sess_lang,
                    zid=session_zid,
                    text_mode=text_mode,
                    config=operation_configuration(self.server.config),
                    resolved_paths=self.server.resolved_paths,
                    theme=req_theme,
                    tsv_path=tsv_path,
                    seq_num=resolved_seq_num,
                    api_token=admitted_token,
                    server_enabled=True,
                    read_only=True,
                    fingerprint=fingerprint,
                )
            self._send_credential_html(html, frame_ancestors=frame_ancestors)
            return

        if text and language:
            raw_query = urllib.parse.urlparse(self.path).query
            bypass_lang_check = (
                _parse_query_flag(qs, 'bypass-lang-check', raw_query)
                or _parse_query_flag(qs, 'force-language', raw_query)
            )

            lookup_gd = self._lookup_goldendict_options(include_defaults=False, api_token=admitted_token)
            disable_css_flag = _parse_optional_query_flag(qs, 'disable-css', raw_query)
            if disable_css_flag is not None:
                lookup_gd['disable_css'] = disable_css_flag
            res = core_lookup(
                text=text,
                language=language,
                target_lang=req_target_lang,
                fmt=qs.get('format', ['html'])[0],
                text_mode=qs.get('text-mode', ['single'])[0],
                sections=qs.get('sections', [None])[0],
                lemma_columns=qs.get('lemma-columns', [None])[0],
                theme=qs.get('theme', [None])[0],
                no_headings=_parse_query_flag(qs, 'no-headings', raw_query),
                disable_css=bool(disable_css_flag),
                config=operation_configuration(self.server.config),
                resolved_paths=self.server.resolved_paths,
                goldendict=lookup_gd,
                bypass_lang_check=bypass_lang_check,
            )
            self._send_credential_html(res["html"], frame_ancestors=frame_ancestors)
            return


        if not text:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing required 'text' or 'session_zid' or 'project_id' query parameter")
        if not language:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing required 'language' query parameter")

    def _route_api_lookup(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'GET':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        admitted_token = self._require_credential_admission(
            method, allow_browser_nav=False
        )
        session_zid = qs.get('session_zid', [None])[0] or qs.get('zid', [None])[0]
        project_id = qs.get('project_id', [None])[0] or qs.get('project', [None])[0]
        text = qs.get('text', [None])[0]
        language = qs.get('language', [None])[0]
        session_zid, language, req_target_lang, default_target_lang = _validate_lookup_query_params(
            session_zid, language, qs.get('target-lang', [None])[0]
        )

        if project_id:
            pid_int = _parse_strict_int(project_id, 'project_id', min_value=1, allow_str=True)
            req_zid = f"project_{pid_int}"
            synthesized = _synthesize_project_strict(
                project_id=pid_int,
                config=operation_configuration(self.server.config),
                resolved_paths=self.server.resolved_paths,
                language=language,
                req_zid=req_zid,
            )

            source_text = synthesized.get("source_text", "")
            sess_lang = synthesized.get("source_language") or language or "en"
            target_lang = synthesized.get("target_language") or default_target_lang
            data_rows = synthesized.get("data_rows", [])
            headers = synthesized.get("headers", [])
            comments = synthesized.get("comments", [])
            sentence_translation = ""
            if synthesized.get("sentences"):
                is_single_para = ((synthesized.get("text_mode") or "single") == 'single' and '\n' not in (source_text or '').strip() and '\r' not in (source_text or '').strip())
                joiner = " " if is_single_para else "\n"
                sentence_translation = joiner.join([
                    (str(s.get("sentence_destination") or "").strip() or str(s.get("sentence_destination2") or "").strip() or str(s.get("sentence_source") or "").strip())
                    for s in synthesized["sentences"]
                ])
            fingerprint = compute_content_fingerprint(data_rows)
            synth_zid = synthesized.get("session_zid") or f"project_{project_id}"

            goldendict = self._lookup_goldendict_options(default_theme='compact')

            html = render_lookup_html(
                text=source_text,
                language=sess_lang,
                target_lang=target_lang,
                config=operation_configuration(self.server.config),
                resolved_paths=self.server.resolved_paths,
                zid=synth_zid,
                goldendict=goldendict,
                comments=comments,
                headers=headers,
                data_rows=data_rows,
                sentence_translation=sentence_translation,
                session_zid=synth_zid,
                api_token="",
                server_enabled=False,
                fingerprint=fingerprint,
                read_only_preview=True,
            )
            self._send_json(200, {
                "ok": True,
                "html": html,
                "project_id": int(project_id),
                "session_zid": synth_zid,
                "language": sess_lang,
                "fingerprint": fingerprint,
                "total_sessions": synthesized.get("total_sessions", 0),
                "total_words": synthesized.get("total_words", 0),
            }, credential_bearing=True)
            return

        if session_zid:
            adapter = get_storage_adapter(operation_configuration(self.server.config), self.server.resolved_paths, read_only=True)
            if getattr(adapter, 'backend_name', '') == 'sqlite' and not adapter.db.db_path.exists():
                raise StructuredError(ErrorCode.CONFIGURATION_ERROR, f"SQLite storage database is unavailable: {adapter.db.db_path}")
            restored, not_found_err = _restore_session_strict(adapter, session_zid)
            if restored is None:
                raise StructuredError(ErrorCode.NOT_FOUND, f"Session '{session_zid}' not found: {not_found_err}")

            source_text = restored.get("source_text", "")
            sess_lang = restored.get("source_language") or language or "en"
            target_lang = restored.get("target_language") or default_target_lang
            headers, data_rows = reword.restored_manifest_rows(restored)
            comments = restored.get("comments", [])
            sentence_translation = restored.get("sentence_translation", "")
            text_mode_val = restored.get("text_mode") or (restored.get("session") or {}).get("text_mode") or "single"
            is_single_para = (text_mode_val == 'single' and '\n' not in (source_text or '').strip() and '\r' not in (source_text or '').strip())
            if is_single_para and sentence_translation:
                sentence_translation = " ".join([p.strip() for p in re.split(r'[\r\n]+', sentence_translation) if p.strip()])

            fingerprint = canonical_sqlite_fingerprint(restored)

            goldendict = self._lookup_goldendict_options(default_theme='compact', api_token=admitted_token)

            html = render_lookup_html(
                text=source_text,
                language=sess_lang,
                target_lang=target_lang,
                config=operation_configuration(self.server.config),
                resolved_paths=self.server.resolved_paths,
                zid=session_zid,
                goldendict=goldendict,
                comments=comments,
                headers=headers,
                data_rows=data_rows,
                sentence_translation=sentence_translation,
                session_zid=session_zid,
                api_token=admitted_token,
                server_enabled=True,
                fingerprint=fingerprint,
            )
            self._send_json(200, {
                "ok": True,
                "html": html,
                "session_zid": session_zid,
                "language": sess_lang,
                "fingerprint": fingerprint
            }, credential_bearing=True)
            return

        if not text:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing required 'text' or 'project_id' query parameter")
        if not language:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing required 'language' query parameter")

        raw_query = urllib.parse.urlparse(self.path).query
        bypass_lang_check = (
            _parse_query_flag(qs, 'bypass-lang-check', raw_query)
            or _parse_query_flag(qs, 'force-language', raw_query)
        )

        lookup_gd = self._lookup_goldendict_options(include_defaults=False, api_token=admitted_token)
        disable_css_flag = _parse_optional_query_flag(qs, 'disable-css', raw_query)
        if disable_css_flag is not None:
            lookup_gd['disable_css'] = disable_css_flag
        res = core_lookup(
            text=text,
            language=language,
            target_lang=req_target_lang,
            fmt='html',
            text_mode=qs.get('text-mode', ['single'])[0],
            sections=qs.get('sections', [None])[0],
            lemma_columns=qs.get('lemma-columns', [None])[0],
            theme=qs.get('theme', [None])[0],
            no_headings=_parse_query_flag(qs, 'no-headings', raw_query),
            disable_css=bool(disable_css_flag),
            config=operation_configuration(self.server.config),
            resolved_paths=self.server.resolved_paths,
            goldendict=lookup_gd,
            bypass_lang_check=bypass_lang_check,
        )
        self._send_json(200, res, credential_bearing=True)
        return

    def _resolve_tag_sentence_idx(
        self, cfg: Any, session_zid_val: str,
        top_sentence_idx: Optional[int], occurrence_targets: Optional[List[Dict[str, Any]]],
    ) -> int:
        if top_sentence_idx is not None:
            return top_sentence_idx
        if occurrence_targets is not None:
            return occurrence_targets[0]["sentence_idx"]
        adapter_ro = getattr(self.server.arbiter, 'storage_adapter', None) or get_storage_adapter(
            cfg, self.server.resolved_paths, read_only=True
        )
        distinct_sentences = set()
        if getattr(adapter_ro, 'backend_name', '') == 'sqlite' and hasattr(adapter_ro, 'db'):
            for w in adapter_ro.db.get_words_by_session(session_zid_val):
                if w.get("sentence_index") is not None:
                    distinct_sentences.add(int(w["sentence_index"]))
        if len(distinct_sentences) > 1:
            raise StructuredError(
                ErrorCode.INVALID_PAYLOAD,
                "Explicit 'sentence_idx' is required when tagging a multi-sentence session",
            )
        return next(iter(distinct_sentences), 1)

    def _route_api_tag(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)

        parsed = _parse_api_tag_request(body)
        cfg = operation_configuration(self.server.config)
        mapping_file = self.server.resolved_paths.get('anki_mapping_file') if self.server.resolved_paths else None
        mapping = load_anki_mapping(mapping_file) if mapping_file else None
        selected_col = resolve_selected_column(mapping)
        sentence_idx_val = self._resolve_tag_sentence_idx(
            cfg, parsed["session_zid"], parsed["top_sentence_idx"], parsed["occurrence_targets"]
        )

        req_zid = generate_server_zid(self.server)
        deltas = _build_tag_deltas(
            parsed["row_id"],
            parsed["token_order"],
            sentence_idx_val,
            selected_col,
            parsed["tag_status"],
            parsed["occurrence_targets"],
        )
        res = self.server.arbiter.save_session(
            session_zid=parsed["session_zid"],
            deltas=deltas,
            fingerprint=parsed["fingerprint"],
            language=parsed["language"],
            zid=req_zid,
        )
        self._send_json(200, {
            "zid": res["zid"],
            "session_zid": res["session_zid"],
            "fingerprint": res["fingerprint"],
        })
        return

    def _route_api_export(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        self._handle_export_request(method, path, require_selected_field=True)
        return

    def _route_confirm_language(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        render_flow_fn = self._resolve_render_flow_fn()
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)
        session_zid = body.get('session_zid') or body.get('zid')
        action = body.get('action')
        if not session_zid:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing required payload field: 'session_zid'")
        if not action or action not in ('process', 'switch', 'keep', 'cancel'):
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, f"Invalid or missing required payload field 'action': '{action}'. Must be 'process', 'switch', 'keep', or 'cancel'")

        if action == 'cancel':
            _cancel_draft_session(session_zid)
            self._send_json(200, {
                "ok": True,
                "action": "cancel",
                "session_zid": session_zid,
            })
            return

        draft, claim_token, committed_lang, draft_busy = _claim_draft_session(
            session_zid, config=operation_configuration(self.server.config)
        )
        if draft_busy:
            raise StructuredError(ErrorCode.ROW_BUSY, f"Draft session '{session_zid}' is currently being confirmed")
        if not draft:
            raise StructuredError(ErrorCode.NOT_FOUND, f"Draft session '{session_zid}' not found or already confirmed")

        try:
            if action == 'process':
                raw_lang = body.get('chosen_source_lang') or body.get('selected_language') or body.get('target_language') or draft.get("language") or "und"
                if not isinstance(raw_lang, str):
                    raise StructuredError(ErrorCode.INVALID_PAYLOAD, 'Invalid concrete study language')
                chosen_source_lang = raw_lang.strip().lower() if raw_lang else "und"
            elif action == 'switch':
                raw_detected = draft.get("mismatch_info", {}).get("detected_language") or draft.get("language")
                chosen_source_lang = raw_detected.strip().lower() if raw_detected else "en"
            elif action == 'keep':
                raw_exp = draft.get("language") or "en"
                chosen_source_lang = raw_exp.strip().lower() if raw_exp else "en"
            else:
                raw_exp = draft.get("language") or "en"
                chosen_source_lang = raw_exp.strip().lower() if raw_exp else "en"

            # Commit concrete language once before launching a tray or session effect.
            if chosen_source_lang and chosen_source_lang != 'und' and committed_lang != chosen_source_lang:
                try:
                    current = preference_store(self.server.config, self.server.resolved_paths).get('default_language')
                    if chosen_source_lang != current:
                        lang_res = set_language(self.server, chosen_source_lang)
                        _sync_request_language(operation_configuration(self.server.config), self.server.config, lang_res)
                        spawn_ahk(['--set-language', chosen_source_lang], base_dir=self.server.resolved_paths.get('base_dir'))
                    _mark_draft_language_committed(session_zid, claim_token, chosen_source_lang)
                except ValueError as error:
                    raise StructuredError(ErrorCode.INVALID_PAYLOAD, str(error)) from error
                except (sqlite3.Error, QueryExecutionError) as error:
                    raise StructuredError(ErrorCode.CONFIGURATION_ERROR, 'SQLite state is unavailable') from error

            raw_tsv = draft.get("tsv_path")
            if raw_tsv and chosen_source_lang != draft.get("language"):
                tsv_path_arg = None
            else:
                tsv_path_arg = Path(raw_tsv) if raw_tsv else None

            # Execute run_render_flow
            api_token = getattr(self.server, 'api_key', '')
            render_out = render_flow_fn(
                text=draft.get("text", ""),
                language=chosen_source_lang,
                zid=session_zid,
                text_mode=draft.get("text_mode", "single"),
                config=operation_configuration(self.server.config),
                resolved_paths=self.server.resolved_paths,
                zoom_level=str(draft.get("zoom", "100")),
                theme=draft.get("theme", "dark"),
                tsv_path=tsv_path_arg,
                seq_num=int(draft["seq_num"]) if draft.get("seq_num") else None,
                spawn_children=False,
                return_children=True,
                api_token=api_token,
                server_enabled=True,
            )
        except BaseException:
            _release_draft_claim(session_zid, claim_token, draft)
            raise

        _complete_draft_session(session_zid, claim_token, draft)
        if isinstance(render_out, tuple):
            html_result, child_args = render_out
        else:
            html_result = render_out
            child_args = getattr(render_out, 'children', [])

        resolved_session_zid = _resolve_rendered_session_zid(html_result, session_zid)
        _remember_session_alias(session_zid, resolved_session_zid)
        session_zid = resolved_session_zid

        # Construct URLs for browser tabs
        port = getattr(self.server, 'server_port', None) or (self.server.server_address[1] if hasattr(self.server, 'server_address') else 18335)
        raw_host = self.server.server_address[0] if hasattr(self.server, 'server_address') else ''
        formatted_host = _format_http_host(normalize_loopback_connect_host(raw_host))
        theme = draft.get("theme", "dark")

        def build_browser_url(s_zid, s_num):
            return f"http://{formatted_host}:{port}/?session_zid={urllib.parse.quote(str(s_zid))}&seq_num={urllib.parse.quote(str(s_num))}&theme={urllib.parse.quote(str(theme))}"

        parent_mode = "full"
        delivery_mode = "container"
        if hasattr(self.server, 'config') and operation_configuration(self.server.config) and operation_configuration(self.server.config).has_section("sentences_mode"):
            parent_mode = operation_configuration(self.server.config).get("sentences_mode", "parent_mode", fallback="full").lower()
            raw_delivery = operation_configuration(self.server.config).get("sentences_mode", "delivery_mode", fallback=None)
            if raw_delivery is not None:
                del_val = raw_delivery.strip().lower()
                delivery_mode = del_val if del_val in ("container", "multi_window") else "container"
            else:
                raw_wtm = operation_configuration(self.server.config).get("sentences_mode", "web_tab_mode", fallback="container").strip().lower()
                delivery_mode = "multi_window" if raw_wtm == "tabs" else "container"

        child_items = []
        i = 0
        curr_seq = 2
        while i < len(child_args):
            arg = child_args[i]
            if arg == "--seq-num" and i + 1 < len(child_args):
                try:
                    curr_seq = int(child_args[i + 1])
                except (ValueError, TypeError) as seq_err:
                    logger.warning("Invalid --seq-num %r in confirm-language args: %s", child_args[i + 1], seq_err)
                i += 2
            elif arg == "--restore" and i + 1 < len(child_args):
                t_path = child_args[i + 1]
                m_zid = re.search(r'(\d{14}(?:-\d+)?)', Path(str(t_path)).name)
                c_zid = m_zid.group(1) if m_zid else session_zid
                child_items.append((curr_seq, c_zid))
                i += 2
            else:
                i += 1

        spawn_urls = []
        if parent_mode != 'stub' or not child_items:
            spawn_urls.append(build_browser_url(session_zid, 1))

        if delivery_mode != 'container':
            for c_seq, c_zid in child_items:
                spawn_urls.append(build_browser_url(c_zid, c_seq))

        spawned_urls = []
        for u in spawn_urls:
            try:
                webbrowser.open_new_tab(u)
                spawned_urls.append(u)
                time.sleep(0.05)
            except Exception as e:
                logger.warning(f"Failed to spawn browser tab for {u}: {e}")

        self._send_json(200, {
            "ok": True,
            "action": action,
            "language": chosen_source_lang,
            "session_zid": session_zid,
            "urls": spawned_urls,
        })
        return

    def _route_spawn_tabs(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)
        if 'urls' in body:
            raw_urls = body.get('urls')
            if not isinstance(raw_urls, list):
                raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Field 'urls' must be a list of URL strings")
        else:
            raw_urls = []

        if not raw_urls and 'children' in body:
            children = body.get('children')
            if children is not None and not isinstance(children, list):
                raise StructuredError(ErrorCode.INVALID_PAYLOAD, "Field 'children' must be a list")
            if isinstance(children, list):
                for c in children:
                    if isinstance(c, dict):
                        z = c.get('zid') or c.get('session_zid')
                        s = c.get('seq_num', '1')
                        if z:
                            raw_urls.append(f"/session/render?session_zid={urllib.parse.quote(str(z))}&seq_num={urllib.parse.quote(str(s))}&bypass_lang_check=true")
                    elif isinstance(c, str):
                        raw_urls.append(c)

        port = getattr(self.server, 'server_port', None) or (self.server.server_address[1] if hasattr(self.server, 'server_address') else 18335)
        raw_host = self.server.server_address[0] if hasattr(self.server, 'server_address') else ''
        base_url = f"http://{_format_http_host(normalize_loopback_connect_host(raw_host))}:{port}"

        allowed_hosts = self._allowed_controller_hosts()
        sanitized_urls = [
            _sanitize_spawn_tab_url(u, base_url, allowed_hosts)
            for u in raw_urls
        ]
        spawned_urls = []
        for full_url in sanitized_urls:
            try:
                webbrowser.open_new_tab(full_url)
                spawned_urls.append(full_url)
            except Exception as e:
                logger.warning(f"Failed to spawn tab for url {_redact_url_tokens(full_url)}: {_redact_url_tokens(str(e))}")

        self._send_json(200, {
            "ok": True,
            "spawned": len(spawned_urls),
            "urls": spawned_urls
        })
        return

    def _route_audio(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        self._audio_request(path)
        return

    def _route_admin_page(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'GET':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        admitted_token = self._require_credential_admission(
            method, allow_browser_nav=True
        )
        desk_dir = Path(__file__).resolve().parent
        admin_html_path = desk_dir / "assets" / "admin.html"
        if not admin_html_path.exists():
            raise StructuredError(ErrorCode.NOT_FOUND, "Admin panel HTML not found")
        from kardenwort_desk import serialize_json_island
        admin_html = admin_html_path.read_text(encoding='utf-8')
        bootstrap_tag = (
            '<script id="kardenwort-admin-bootstrap" type="application/json">'
            + serialize_json_island({"api_token": admitted_token})
            + '</script>\n    '
        )
        if '<script src="/assets/admin.js"></script>' in admin_html:
            admin_html = admin_html.replace(
                '<script src="/assets/admin.js"></script>',
                bootstrap_tag + '<script src="/assets/admin.js"></script>',
                1,
            )
        else:
            admin_html = admin_html.replace('</body>', bootstrap_tag + '</body>', 1)
        self._send_credential_html(admin_html)
        return

    def _route_static_assets(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'GET':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        desk_dir = Path(__file__).resolve().parent
        assets_dir = (desk_dir / "assets").resolve()
        if path in ('/admin.css', '/admin.js'):
            req_rel = path.lstrip('/')
        else:
            req_rel = path[len('/assets/'):]

        from kardenwort_assets import resolve_static_asset
        native_root = getattr(self.server, 'resolved_paths', {}).get('autohotkey_dir')
        try:
            target_path = resolve_static_asset(assets_dir, req_rel, native_root)
        except ValueError as exc:
            raise StructuredError(ErrorCode.UNAUTHORIZED, "Path traversal forbidden") from exc
        except FileNotFoundError as exc:
            raise StructuredError(ErrorCode.NOT_FOUND, f"Static asset '{req_rel}' not found") from exc

        self._serve_static_file(target_path)
        return

    def _route_static_web(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'GET':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        desk_dir = Path(__file__).resolve().parent
        web_dir = (desk_dir / "web").resolve()

        if path in ('/', '/index.html'):
            target_path = (web_dir / "index.html").resolve()
        elif path == '/favicon.ico':
            target_path = (web_dir / "favicon.ico").resolve()
            if not target_path.exists():
                target_path = (desk_dir / "assets" / "favicon.ico").resolve()
            if not target_path.exists():
                target_path = (desk_dir / "assets" / "numbers" / "1.ico").resolve()
        elif path.startswith('/web/'):
            req_rel = path[len('/web/'):]
            target_path = (web_dir / req_rel).resolve()
        else:
            req_rel = path.lstrip('/')
            target_path = (web_dir / req_rel).resolve()

        allowed = False
        try:
            target_path.relative_to(web_dir)
            allowed = True
        except ValueError:
            if path == '/favicon.ico':
                try:
                    target_path.relative_to((desk_dir / "assets").resolve())
                    allowed = True
                except ValueError:
                    pass

        if not allowed:
            raise StructuredError(ErrorCode.UNAUTHORIZED, "Path traversal forbidden")

        if not target_path.exists() or not target_path.is_file():
            raise StructuredError(ErrorCode.NOT_FOUND, f"Static asset '{path}' not found")

        self._serve_static_file(target_path)
        return

    def _route_admin_projects(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        from kardenwort_db import KardenwortDB
        if method == 'GET':
            self._authenticate_token(require_configured=True)
            db = KardenwortDB(config=operation_configuration(self.server.config), resolved_paths=self.server.resolved_paths, read_only=True)
            tree = _call_admin_db(db.get_project_tree)
            self._send_json(200, {"ok": True, "projects": tree})
            return
        elif method == 'POST':
            body = self._read_json_body()
            self._authenticate_token(body, require_configured=True)
            db = KardenwortDB(config=operation_configuration(self.server.config), resolved_paths=self.server.resolved_paths)
            title = body.get('title')
            if not title:
                raise StructuredError(ErrorCode.MISSING_FIELD, "Missing 'title' in project payload")
            slug = body.get('slug')
            parent_id = body.get('parent_id')
            parsed_parent_id = _parse_strict_int(parent_id, 'parent_id', min_value=1) if parent_id is not None else None
            description = body.get('description', '')
            project_id = _call_admin_db(
                lambda: db.create_project(
                    title=title,
                    slug=slug,
                    parent_id=parsed_parent_id,
                    description=description,
                )
            )
            self._send_json(200, {"ok": True, "project_id": project_id})
            return
        else:
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")

    def _route_admin_projects_update(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)
        project_id = body.get('project_id')
        if project_id is None:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing 'project_id' in payload")
        pid_int = _parse_strict_int(project_id, 'project_id', min_value=1)
        updates = {k: v for k, v in body.items() if k in ('title', 'slug', 'description', 'parent_id', 'order_index')}
        if updates.get('parent_id') is not None:
            updates['parent_id'] = _parse_strict_int(updates['parent_id'], 'parent_id', min_value=1)
        if 'order_index' in updates:
            updates['order_index'] = _parse_strict_int(updates['order_index'], 'order_index', min_value=0)
        from kardenwort_db import KardenwortDB
        db = KardenwortDB(config=operation_configuration(self.server.config), resolved_paths=self.server.resolved_paths)
        ok = _call_admin_db(lambda: db.update_project(pid_int, updates))
        self._send_json(200, {"ok": ok, "project_id": pid_int})
        return

    def _route_admin_projects_delete(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)
        project_id = body.get('project_id')
        if project_id is None:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing 'project_id' in payload")
        pid_int = _parse_strict_int(project_id, 'project_id', min_value=1)
        from kardenwort_db import KardenwortDB
        db = KardenwortDB(config=operation_configuration(self.server.config), resolved_paths=self.server.resolved_paths)
        ok = _call_admin_db(lambda: db.soft_delete_project(pid_int))
        self._send_json(200, {"ok": ok, "project_id": pid_int})
        return

    def _route_admin_projects_link(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)
        project_id = body.get('project_id')
        session_zid = body.get('session_zid')
        if project_id is None:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing 'project_id' in payload")
        if not session_zid:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing 'session_zid' in payload")
        pid_int = _parse_strict_int(project_id, 'project_id', min_value=1)
        from kardenwort_db import KardenwortDB
        db = KardenwortDB(config=operation_configuration(self.server.config), resolved_paths=self.server.resolved_paths)
        ok = _call_admin_db(lambda: db.link_session_to_project(pid_int, str(session_zid)))
        self._send_json(200, {"ok": ok, "project_id": pid_int, "session_zid": session_zid})
        return

    def _parse_admin_membership_precondition(self) -> Optional[AdminMembershipPrecondition]:
        raw_values = self.headers.get_all(ADMIN_MEMBERSHIP_HEADER) if self.headers else None
        if not raw_values:
            return None
        if len(raw_values) > 1:
            raise StructuredError(
                ErrorCode.INVALID_PAYLOAD,
                f"Duplicate '{ADMIN_MEMBERSHIP_HEADER}' header",
            )
        try:
            return parse_admin_membership_token(raw_values[0])
        except AdminContractError as err:
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, err.message) from err

    def _route_admin_projects_batch_link(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)
        project_id = body.get('project_id')
        if project_id is None:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing 'project_id' in payload")
        pid_int = _parse_strict_int(project_id, 'project_id', min_value=1)
        scope = _parse_batch_scope(body)
        precondition = self._parse_admin_membership_precondition()

        from kardenwort_db import KardenwortDB
        db = KardenwortDB(config=operation_configuration(self.server.config), resolved_paths=self.server.resolved_paths)

        if scope.mode == 'all_matching':
            filt = scope.filter
            linked_count = _call_admin_db(
                lambda: db.link_sessions_batch(
                    project_id=pid_int,
                    session_zids=None,
                    query=filt.query,
                    language=filt.language,
                    assigned=filt.assigned,
                    filter_project_id=filt.project_id,
                    excluded_zids=list(scope.excluded_zids),
                    expected_membership=precondition,
                )
            )
        else:
            linked_count = _call_admin_db(
                lambda: db.link_sessions_batch(
                    project_id=pid_int,
                    session_zids=list(scope.session_zids),
                    expected_membership=precondition,
                )
            )
        self._send_json(200, {"ok": True, "project_id": pid_int, "linked_count": linked_count})
        return

    def _route_admin_projects_unlink(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)
        project_id = body.get('project_id')
        session_zid = body.get('session_zid')
        if project_id is None:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing 'project_id' in payload")
        if not session_zid:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing 'session_zid' in payload")
        pid_int = _parse_strict_int(project_id, 'project_id', min_value=1)
        from kardenwort_db import KardenwortDB
        db = KardenwortDB(config=operation_configuration(self.server.config), resolved_paths=self.server.resolved_paths)
        ok = db.unlink_session_from_project(pid_int, str(session_zid))
        self._send_json(200, {"ok": ok, "project_id": pid_int, "session_zid": session_zid})
        return

    def _route_admin_projects_reorder(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)
        project_id = body.get('project_id')
        session_zids = body.get('session_zids', [])
        if project_id is None:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing 'project_id' in payload")
        pid_int = _parse_strict_int(project_id, 'project_id', min_value=1)
        if not isinstance(session_zids, list):
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, "'session_zids' must be a list")
        from kardenwort_db import KardenwortDB
        db = KardenwortDB(config=operation_configuration(self.server.config), resolved_paths=self.server.resolved_paths)
        ok = db.reorder_project_sessions(pid_int, session_zids)
        self._send_json(200, {"ok": ok, "project_id": pid_int, "session_zids": session_zids})
        return

    @staticmethod
    def _parse_optional_export_deck_language(raw: Any) -> Optional[str]:
        try:
            return tsv_contracts.validate_optional_export_language(raw)
        except tsv_contracts.TsvContractError as err:
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, err.message) from err

    def _route_admin_projects_export_deck(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)
        project_id = body.get('project_id')
        if project_id is None:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing 'project_id' in payload")
        pid_int = _parse_strict_int(project_id, 'project_id', min_value=1)
        lang = self._parse_optional_export_deck_language(body.get('language'))
        req_zid = generate_server_zid(self.server)
        res = _call_admin_db(
            lambda: aggregate_project_materials(
                project_id=pid_int,
                config=operation_configuration(self.server.config),
                resolved_paths=self.server.resolved_paths,
                language=lang,
                zid=req_zid,
            )
        )
        self._send_json(200, res)
        return

    @staticmethod
    def _allocate_project_materialize_zid(attempt: int) -> str:
        return (datetime.now(timezone.utc) + timedelta(seconds=attempt)).strftime("%Y%m%d%H%M%S")

    @staticmethod
    def _build_reused_project_payload(
        adapter: Any,
        target_zid: str,
        req: admin_contracts.ProjectSynthesisRequest,
        connection=None,
    ) -> Dict[str, Any]:
        restored_existing = adapter.restore_session(target_zid, connection=connection)
        return {
            "ok": True,
            "materialized": True,
            "reused": True,
            "session_zid": target_zid,
            "project_id": req.project_id,
            "slug": restored_existing.get("slug") or f"project_{req.project_id}",
            "source_language": restored_existing.get("source_language") or req.effective_language or "en",
            "target_language": restored_existing.get("target_language") or "ru",
            "fingerprint": canonical_sqlite_fingerprint(restored_existing),
        }

    @staticmethod
    def _verify_or_reject_existing_project_target(
        db: Any,
        adapter: Any,
        existing_row: Any,
        target_zid: str,
        req: admin_contracts.ProjectSynthesisRequest,
        *,
        is_explicit_identity: bool,
        connection=None,
    ) -> Optional[Dict[str, Any]]:
        if existing_row is None:
            return None
        if not is_explicit_identity:
            raise _ProjectZidCollisionRetry()
        existing = dict(existing_row)
        receipt = db.get_project_materialization_receipt(target_zid, connection=connection)
        is_valid_replay = (
            existing.get("deleted_at") is None
            and existing.get("synthesized_project_id") == req.project_id
            and admin_contracts.verify_project_materialization_receipt(
                receipt,
                session_zid=target_zid,
                project_id=req.project_id,
                normalized_language=req.normalized_language,
                enrich_headings=req.enrich_headings,
            )
        )
        if not is_valid_replay:
            raise StructuredError(
                ErrorCode.ROW_STALE,
                f"Session ZID '{target_zid}' is occupied or has incompatible/missing materialization proof",
            )
        return ControllerRequestHandler._build_reused_project_payload(
            adapter, target_zid, req, connection=connection
        )

    @staticmethod
    def _build_materialized_session_rec(
        res: Dict[str, Any],
        target_zid: str,
        req: admin_contracts.ProjectSynthesisRequest,
        cfg: Any,
    ) -> Dict[str, Any]:
        sess_lang = res.get("source_language") or req.effective_language or "en"
        target_lang = res.get("target_language") or cfg.get(SEC_SETTINGS, "default_target_language", fallback="ru")
        raw_text = res.get("source_raw_text")
        return {
            "zid": target_zid,
            "slug": res.get("slug") or f"project_{req.project_id}",
            "source_language": sess_lang,
            "target_language": target_lang,
            "text_mode": "multi",
            "source_raw_text": res.get("source_text", "") if raw_text is None else raw_text,
            "synthesized_project_id": req.project_id,
        }

    @staticmethod
    def _build_materialized_bundle_records(
        res: Dict[str, Any],
        target_zid: str,
        req: admin_contracts.ProjectSynthesisRequest,
        cfg: Any,
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]]]:
        session_rec = ControllerRequestHandler._build_materialized_session_rec(res, target_zid, req, cfg)
        rebound_sents = [{**s, "session_zid": target_zid} for s in (res.get("sentences") or ())]
        rebound_words = [{**w, "session_zid": target_zid} for w in (res.get("words") or ())]
        return session_rec, rebound_sents, rebound_words

    @staticmethod
    def _write_materialized_bundle_in_tx(
        db: Any,
        conn: Any,
        session_rec: Dict[str, Any],
        rebound_sents: List[Dict[str, Any]],
        rebound_words: List[Dict[str, Any]],
        target_zid: str,
        req: admin_contracts.ProjectSynthesisRequest,
        res: Dict[str, Any],
        digest: str,
    ) -> None:
        try:
            db.save_session_bundle(
                session=session_rec,
                sentences=rebound_sents,
                words=rebound_words,
                zid=target_zid,
                connection=conn,
                insert_only=True,
                save_mode=bundle_contracts.SAVE_MODE_REPLACE,
            )
            db.insert_overview_selections_in_tx(
                conn, target_zid, res.get("member_overview_selections") or (), require_table=True
            )
            db.insert_project_materialization_receipt(
                session_zid=target_zid,
                project_id=req.project_id,
                normalized_language=req.normalized_language,
                enrich_headings=req.enrich_headings,
                command_digest=digest,
                connection=conn,
            )
        except QuerySecurityError as err:
            code = ErrorCode.ROW_STALE if err.error_code == "ROW_STALE" else ErrorCode.INVALID_STATE
            raise StructuredError(code, err.message) from err

    @staticmethod
    def _commit_project_materialization_tx(
        db: Any,
        adapter: Any,
        res: Dict[str, Any],
        target_zid: str,
        req: admin_contracts.ProjectSynthesisRequest,
        cfg: Any,
        *,
        is_explicit_identity: bool,
    ) -> Dict[str, Any]:
        session_rec, rebound_sents, rebound_words = ControllerRequestHandler._build_materialized_bundle_records(
            res, target_zid, req, cfg
        )
        digest = admin_contracts.compute_project_materialization_digest(
            target_zid, req.project_id, req.normalized_language, req.enrich_headings
        )
        with db.get_connection(zid=target_zid) as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            existing_row = conn.execute("SELECT * FROM sessions WHERE zid = ?;", (target_zid,)).fetchone()
            reused = ControllerRequestHandler._verify_or_reject_existing_project_target(
                db, adapter, existing_row, target_zid, req, is_explicit_identity=is_explicit_identity, connection=conn
            )
            if reused is not None:
                return reused
            current_fp = db.compute_project_synthesis_inputs_fingerprint(req.project_id, connection=conn)
            if current_fp is None or current_fp != res.get("inputs_fingerprint"):
                raise StructuredError(
                    ErrorCode.ROW_STALE,
                    f"Project '{req.project_id}' inputs changed during materialization; retry with a fresh command",
                )
            ControllerRequestHandler._write_materialized_bundle_in_tx(
                db, conn, session_rec, rebound_sents, rebound_words, target_zid, req, res, digest
            )
        payload = dict(res)
        payload["session_zid"] = target_zid
        payload["sentences"] = rebound_sents
        payload["words"] = rebound_words
        payload["materialized"] = True
        payload["reused"] = False
        return payload

    def _decode_project_synthesis_request(
        self, method: str, qs: Dict[str, List[str]]
    ) -> admin_contracts.ProjectSynthesisRequest:
        try:
            if method == 'POST':
                body = self._read_json_body()
                self._authenticate_token(body, require_configured=True)
                return admin_contracts.decode_project_synthesis_post_request(body)
            self._authenticate_token(require_configured=True)
            strict_qs = urllib.parse.parse_qs(
                urllib.parse.urlparse(self.path).query, keep_blank_values=True
            )
            return admin_contracts.decode_project_synthesis_get_request(strict_qs)
        except admin_contracts.AdminContractError as err:
            code = ErrorCode.MISSING_FIELD if err.error_code == "MISSING_FIELD" else ErrorCode.INVALID_PAYLOAD
            raise StructuredError(code, err.message) from err

    @staticmethod
    def _try_reuse_explicit_materialization(
        db: Any,
        adapter: Any,
        initial_zid: str,
        req: admin_contracts.ProjectSynthesisRequest,
    ) -> Optional[Dict[str, Any]]:
        with db.get_connection(read_only=True, zid=initial_zid) as ro_conn:
            existing_row = ro_conn.execute("SELECT * FROM sessions WHERE zid = ?;", (initial_zid,)).fetchone()
            return ControllerRequestHandler._verify_or_reject_existing_project_target(
                db, adapter, existing_row, initial_zid, req, is_explicit_identity=True, connection=ro_conn
            )

    def _commit_materialized_with_retries(
        self,
        db: Any,
        adapter: Any,
        prepared: Dict[str, Any],
        initial_zid: str,
        req: admin_contracts.ProjectSynthesisRequest,
        cfg: Any,
        is_explicit: bool,
    ) -> Dict[str, Any]:
        max_attempts = 1 if is_explicit else 8
        for attempt in range(max_attempts):
            target_zid = initial_zid if attempt == 0 else self._allocate_project_materialize_zid(attempt)
            try:
                return _call_admin_db(
                    lambda z=target_zid: self._commit_project_materialization_tx(
                        db, adapter, prepared, z, req, cfg, is_explicit_identity=is_explicit
                    )
                )
            except _ProjectZidCollisionRetry:
                continue
        raise StructuredError(ErrorCode.ROW_STALE, "Unable to allocate a fresh session ZID for materialization")

    def _materialize_project_snapshot(
        self, cfg: Any, req: admin_contracts.ProjectSynthesisRequest
    ) -> Dict[str, Any]:
        adapter = SqliteStorageAdapter(config=cfg, resolved_paths=self.server.resolved_paths)
        db = adapter.db
        is_explicit = req.requested_session_zid is not None
        initial_zid = req.requested_session_zid or self._allocate_project_materialize_zid(0)
        _call_admin_db(lambda: db.run_migrations(zid=initial_zid))
        if is_explicit:
            reused = _call_admin_db(lambda: self._try_reuse_explicit_materialization(db, adapter, initial_zid, req))
            if reused is not None:
                return reused
        prepared = _call_admin_db(
            lambda: synthesize_project_materials(
                project_id=req.project_id,
                config=cfg,
                resolved_paths=self.server.resolved_paths,
                language=req.effective_language,
                zid=initial_zid,
                read_only=False,
                enrich_headings=req.enrich_headings,
            )
        )
        return self._commit_materialized_with_retries(db, adapter, prepared, initial_zid, req, cfg, is_explicit)

    def _route_admin_projects_synthesize(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method not in ('GET', 'POST'):
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        req = self._decode_project_synthesis_request(method, qs)
        cfg = operation_configuration(self.server.config)
        if not req.materialize:
            req_zid = generate_server_zid(self.server)
            res = _call_admin_db(
                lambda: synthesize_project_materials(
                    project_id=req.project_id,
                    config=cfg,
                    resolved_paths=self.server.resolved_paths,
                    language=req.effective_language,
                    zid=req_zid,
                    read_only=True,
                    enrich_headings=False,
                )
            )
            self._send_json(200, res)
            return
        payload = self._materialize_project_snapshot(cfg, req)
        self._send_json(200, payload)
        return

    def _route_admin_sessions(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'GET':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        self._authenticate_token(require_configured=True)

        query = qs.get('query', [None])[0] or qs.get('q', [None])[0]
        language = qs.get('language', [None])[0] or qs.get('lang', [None])[0]
        assigned_raw = qs.get('assigned', [None])[0]
        project_id_raw = qs.get('project_id', [None])[0]
        limit_raw = qs.get('limit', [None])[0]
        offset_raw = qs.get('offset', [None])[0]

        limit = _parse_strict_int(limit_raw, 'limit', min_value=1, max_value=1000, allow_str=True) if limit_raw is not None else 50
        offset = _parse_strict_int(offset_raw, 'offset', min_value=0, allow_str=True) if offset_raw is not None else 0
        project_id = _parse_strict_int(project_id_raw, 'project_id', min_value=1, allow_str=True) if project_id_raw is not None and str(project_id_raw).strip() != '' else None

        from kardenwort_db import KardenwortDB
        db = KardenwortDB(config=operation_configuration(self.server.config), resolved_paths=self.server.resolved_paths, read_only=True)
        sessions, total_count, membership_fingerprint = _call_admin_db(
            lambda: db.search_sessions_with_membership(
                query=query,
                language=language,
                assigned=assigned_raw,
                project_id=project_id,
                limit=limit,
                offset=offset,
            )
        )
        self._send_json(200, {
            "ok": True,
            "sessions": sessions,
            "total_count": total_count,
            "limit": limit,
            "offset": offset,
            "membership_fingerprint": membership_fingerprint,
        })
        return

    def _route_admin_sessions_delete(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)
        session_zid = body.get('session_zid') or body.get('zid')
        if not session_zid:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing 'session_zid' in payload")
        from kardenwort_db import KardenwortDB
        db = KardenwortDB(config=operation_configuration(self.server.config), resolved_paths=self.server.resolved_paths)
        ok = db.soft_delete_session(str(session_zid))
        if ok and hasattr(self.server, 'arbiter') and self.server.arbiter:
            self.server.arbiter.invalidate_deleted_sessions([str(session_zid)])
        self._send_json(200, {"ok": ok, "session_zid": session_zid})
        return

    def _route_admin_sessions_batch_delete(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)
        scope = _parse_batch_scope(body)
        precondition = self._parse_admin_membership_precondition()

        from kardenwort_db import KardenwortDB
        db = KardenwortDB(config=operation_configuration(self.server.config), resolved_paths=self.server.resolved_paths)

        if scope.mode == 'all_matching':
            filt = scope.filter
            deleted_zids = _call_admin_db(
                lambda: db.soft_delete_sessions_batch_returning(
                    session_zids=None,
                    query=filt.query,
                    language=filt.language,
                    assigned=filt.assigned,
                    project_id=filt.project_id,
                    excluded_zids=list(scope.excluded_zids),
                    expected_membership=precondition,
                )
            )
        else:
            deleted_zids = _call_admin_db(
                lambda: db.soft_delete_sessions_batch_returning(
                    session_zids=list(scope.session_zids),
                    expected_membership=precondition,
                )
            )
        if deleted_zids and hasattr(self.server, 'arbiter') and self.server.arbiter:
            self.server.arbiter.invalidate_deleted_sessions(deleted_zids)
        deleted_count = len(deleted_zids)
        self._send_json(200, {"ok": True, "deleted_count": deleted_count})
        return

    @staticmethod
    def _first_nonempty_str(*values: Any) -> str:
        for val in values:
            if val:
                return str(val)
        return ""

    def _resolve_session_tsv_filename(self, target_zid: str, restored: Dict[str, Any]) -> str:
        nested = restored.get("session") if isinstance(restored.get("session"), dict) else {}
        slug = self._first_nonempty_str(nested.get("slug"), restored.get("slug"))
        lang = self._first_nonempty_str(
            nested.get("source_language"),
            nested.get("source_lang"),
            restored.get("source_language"),
            restored.get("language"),
        )
        slug_part = f"-{slug}" if slug else ""
        lang_part = f".{lang}" if lang else ""
        return f"{target_zid}{slug_part}{lang_part}.tsv"

    @staticmethod
    def _strip_legacy_restore_comments(comments: List[str]) -> List[str]:
        return [c for c in comments if not str(c).startswith("# Restored from SQLite session ")]

    @staticmethod
    def _build_download_meta_line(
        adapter: Any,
        restored: Dict[str, Any],
        headers: List[str],
        data_rows: List[List[str]],
    ) -> str:
        pinned_roles = restored.get("pinned_role_fields")
        role_fields = (
            pinned_roles
            if isinstance(pinned_roles, dict)
            else (adapter._role_fields(headers) if hasattr(adapter, "_role_fields") else {})
        )
        ov_coords = restored.get("overview_selection_coords")
        leg_ev = restored.get("legacy_extra_evidence")
        try:
            return tsv_contracts.build_desk_tsv_metadata_comment(
                session=restored["session"],
                sentences=restored["sentences"],
                words=restored["words"],
                headers=headers,
                data_rows=data_rows,
                role_fields=role_fields,
                overview_selections=() if ov_coords is None else ov_coords,
                legacy_evidence=() if leg_ev is None else leg_ev,
            )
        except tsv_contracts.TsvContractError as err:
            err_code = (
                ErrorCode.AMBIGUOUS_OCCURRENCE
                if err.error_code == "AMBIGUOUS_OCCURRENCE"
                else ErrorCode.INVALID_STATE
            )
            raise StructuredError(err_code, err.message) from err

    @staticmethod
    def _build_download_tsv_comments(
        adapter: Any,
        restored: Dict[str, Any],
        headers: List[str],
        data_rows: List[List[str]],
    ) -> List[str]:
        comments = list(restored.get("comments") or ())
        if restored.get("legacy_export_blocked_reason"):
            raise StructuredError(ErrorCode.AMBIGUOUS_OCCURRENCE, str(restored["legacy_export_blocked_reason"]))
        has_bundle = isinstance(restored.get("session"), dict) and {"sentences", "words"}.issubset(restored)
        if not has_bundle:
            return comments
        meta_line = ControllerRequestHandler._build_download_meta_line(adapter, restored, headers, data_rows)
        return [meta_line, *ControllerRequestHandler._strip_legacy_restore_comments(comments)]

    @staticmethod
    def _serialize_session_download_tsv(adapter: Any, restored: Dict[str, Any]) -> Tuple[bytes, int]:
        headers = list(restored.get("headers") or ())
        data_rows = list(restored.get("data_rows") or ())
        comments = ControllerRequestHandler._build_download_tsv_comments(adapter, restored, headers, data_rows)
        tsv_data = tsv_contracts.serialize_logical_tsv(comments, headers, data_rows).encode("utf-8")
        if len(tsv_data) > MAX_IMPORT_TSV_BYTES:
            raise StructuredError(
                ErrorCode.INVALID_STATE,
                f"Serialized session TSV exceeds {MAX_IMPORT_TSV_BYTES} byte limit.",
            )
        return tsv_data, len(data_rows)

    @staticmethod
    def _read_overview_coords_if_present(db: Any, adapter: Any, target_zid: str, conn: Any) -> Any:
        if hasattr(adapter, "get_overview_selection_entries"):
            return adapter.get_overview_selection_entries(target_zid, zid=target_zid, _connection=conn)
        if hasattr(adapter, "get_overview_selection_coords"):
            return sorted(adapter.get_overview_selection_coords(target_zid, zid=target_zid, _connection=conn))
        return []

    @staticmethod
    def _read_sqlite_download_snapshot(db: Any, adapter: Any, target_zid: str, conn: Any) -> Dict[str, Any]:
        if hasattr(adapter, "build_download_transfer_snapshot"):
            return adapter.build_download_transfer_snapshot(target_zid, connection=conn)
        restored = adapter.restore_session(
            target_zid, include_overview_selections=False, connection=conn
        )
        overview_coords = ControllerRequestHandler._read_overview_coords_if_present(
            db, adapter, target_zid, conn
        )
        restored["overview_selection_coords"] = list(overview_coords)
        return restored

    @staticmethod
    def _read_session_for_download(adapter: Any, target_zid: str) -> Dict[str, Any]:
        """Read authoritative transfer snapshot and Overview coords from one read-only SQLite transaction."""
        db = getattr(adapter, "db", None)
        if db is None or not hasattr(db, "get_connection"):
            restored, not_found_err = _restore_session_strict(adapter, target_zid)
            if restored is None:
                raise StructuredError(ErrorCode.NOT_FOUND, f"Session '{target_zid}' not found: {not_found_err}")
            return restored
        try:
            with db.get_connection(read_only=True) as conn:
                return ControllerRequestHandler._read_sqlite_download_snapshot(db, adapter, target_zid, conn)
        except StructuredError:
            raise
        except Exception as exc:
            if _is_not_found_fault(exc):
                raise StructuredError(ErrorCode.NOT_FOUND, f"Session '{target_zid}' not found: {exc}") from exc
            raise _translate_storage_fault(exc, f"session '{target_zid}'") from exc

    @staticmethod
    def _session_tsv_response_headers(
        filename: str,
        restored: Dict[str, Any],
        logical_row_count: int,
    ) -> Dict[str, str]:
        headers = {
            'Content-Disposition': _content_disposition_attachment(filename),
            'X-Desk-TSV-Row-Count': str(int(logical_row_count)),
        }
        warnings = list(restored.get("restore_warnings") or ())
        if warnings:
            headers['X-Kardenwort-Restore-Warnings'] = f"legacy_extra_warnings={len(warnings)}"
        return headers

    def _route_session_tsv(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        session_tsv_match = match
        if method != 'GET':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        self._authenticate_token(require_configured=True)
        target_zid = session_tsv_match.group(1)
        adapter = get_storage_adapter(operation_configuration(self.server.config), self.server.resolved_paths, read_only=True)
        restored = self._read_session_for_download(adapter, target_zid)

        tsv_data, logical_row_count = self._serialize_session_download_tsv(adapter, restored)
        filename = self._resolve_session_tsv_filename(target_zid, restored)
        self._send_bytes(
            200,
            tsv_data,
            'text/tab-separated-values; charset=utf-8',
            extra_headers=self._session_tsv_response_headers(filename, restored, logical_row_count),
        )
        return

    @staticmethod
    def _persist_import_bundle_in_tx(db: Any, bundle: Dict[str, Any], *, req_zid: str) -> str:
        """Persist imported session, sentences, words, and Overview selections in one transaction."""
        overview_coords = list(bundle.get("overview_selections") or ())
        with db.get_connection(zid=req_zid) as conn:
            created_zid = db.save_session_bundle(
                session=bundle["session"],
                sentences=bundle["sentences"],
                words=bundle["words"],
                zid=req_zid,
                connection=conn,
                insert_only=True,
                save_mode=bundle_contracts.SAVE_MODE_REPLACE,
            )
            if overview_coords:
                db.insert_overview_selections_in_tx(
                    conn, created_zid, overview_coords, require_table=True
                )
            return created_zid

    @staticmethod
    def _rebind_import_bundle_zid(bundle: Dict[str, Any], attempt: int) -> None:
        fresh_zid = generate_unique_zid()
        if fresh_zid == bundle["session"]["zid"]:
            fresh_zid = f"{fresh_zid}-{attempt + 1}"
        bundle["session"]["zid"] = fresh_zid
        for s in bundle["sentences"]:
            s["session_zid"] = fresh_zid
        for w in bundle["words"]:
            w["session_zid"] = fresh_zid

    @staticmethod
    def _handle_import_security_error(
        err: QuerySecurityError,
        *,
        is_explicit_identity: bool,
        attempt: int,
        max_attempts: int,
    ) -> None:
        if err.error_code == "INVALID_STATE":
            raise StructuredError(ErrorCode.INVALID_STATE, err.message) from err
        if err.error_code != "ROW_STALE":
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, err.message) from err
        if is_explicit_identity or attempt + 1 >= max_attempts:
            raise StructuredError(ErrorCode.ROW_STALE, err.message) from err

    @staticmethod
    def _insert_imported_bundle(
        db: Any,
        bundle: Dict[str, Any],
        *,
        is_explicit_identity: bool,
        req_zid: str,
    ) -> str:
        """Persist an imported TSV bundle strictly insert-only; retry fresh ID only when unnumbered."""
        max_attempts = 1 if is_explicit_identity else 8
        for attempt in range(max_attempts):
            try:
                return ControllerRequestHandler._persist_import_bundle_in_tx(db, bundle, req_zid=req_zid)
            except QuerySecurityError as err:
                ControllerRequestHandler._handle_import_security_error(
                    err, is_explicit_identity=is_explicit_identity, attempt=attempt, max_attempts=max_attempts
                )
                ControllerRequestHandler._rebind_import_bundle_zid(bundle, attempt)
            except sqlite3.Error as err:
                raise StructuredError(
                    ErrorCode.QUERY_FAILED,
                    f"Failed to persist imported session bundle atomically: {err}",
                ) from err
        raise StructuredError(ErrorCode.ROW_STALE, "Import conflict: unable to allocate a fresh session ZID.")

    def _parse_import_tsv_request(
        self,
        qs: Dict[str, List[str]],
    ) -> Tuple[str, Optional[str], Optional[str], bool, Optional[str], Optional[str]]:
        content_type = self.headers.get('Content-Type', '')
        raw_query = urllib.parse.urlparse(getattr(self, 'path', '') or '').query
        full_qs = urllib.parse.parse_qs(raw_query, keep_blank_values=True) if raw_query else qs

        body_session_zid = None
        body_zid = None
        body_filename = None
        body_lang = None
        body_slug = None

        if 'application/json' in content_type.lower():
            body = self._read_json_body(max_bytes=MAX_IMPORT_TSV_BYTES)
            self._authenticate_token(body, require_configured=True)
            try:
                tsv_contracts.reject_forbidden_http_import_path_params(full_qs, body)
                tsv_content = tsv_contracts.extract_json_tsv_content(body)
            except tsv_contracts.TsvContractError as err:
                err_code = ErrorCode.MISSING_FIELD if err.error_code == "MISSING_FIELD" else ErrorCode.INVALID_PAYLOAD
                raise StructuredError(err_code, err.message) from err
            if len(tsv_content.encode("utf-8")) > MAX_IMPORT_TSV_BYTES:
                raise StructuredError(
                    ErrorCode.INVALID_PAYLOAD,
                    f"TSV payload exceeds {MAX_IMPORT_TSV_BYTES} byte limit.",
                )
            body_filename = body.get('filename')
            body_session_zid = body.get('session_zid')
            body_zid = body.get('zid')
            body_lang = body.get('language')
            body_slug = body.get('slug')
        else:
            self._authenticate_token(require_configured=True)
            try:
                tsv_contracts.reject_forbidden_http_import_path_params(full_qs)
            except tsv_contracts.TsvContractError as err:
                raise StructuredError(ErrorCode.INVALID_PAYLOAD, err.message) from err
            tsv_bytes = self._read_bounded_body(MAX_IMPORT_TSV_BYTES)
            if not tsv_bytes:
                raise StructuredError(ErrorCode.MISSING_FIELD, "Missing 'tsv_content' in payload")
            try:
                tsv_content = tsv_contracts.decode_strict_utf8(tsv_bytes, label="TSV upload body")
            except tsv_contracts.TsvContractError as err:
                raise StructuredError(ErrorCode.INVALID_PAYLOAD, err.message) from err

        try:
            resolved_zid, is_explicit_identity, filename, lang, slug = (
                tsv_contracts.reduce_import_request_params(
                    full_qs,
                    body_session_zid=body_session_zid,
                    body_zid=body_zid,
                    body_filename=body_filename,
                    body_language=body_lang,
                    body_slug=body_slug,
                )
            )
        except tsv_contracts.TsvContractError as err:
            raise StructuredError(ErrorCode.INVALID_PAYLOAD, err.message) from err
        return tsv_content, filename, resolved_zid, is_explicit_identity, lang, slug

    @staticmethod
    def _build_import_tsv_response(bundle: Dict[str, Any], created_zid: str, req_zid: str) -> Dict[str, Any]:
        return {
            "ok": True,
            "session_zid": created_zid,
            "slug": bundle["session"].get("slug", ""),
            "source_language": bundle["session"].get("source_language", ""),
            "sentences_count": len(bundle["sentences"]),
            "words_count": len(bundle["words"]),
            "identity_mode": bundle.get("identity_mode"),
            "identity_inferred": bool(bundle.get("identity_inferred", False)),
            "overview_selections_mode": bundle.get("overview_selections_mode"),
            "overview_selections_available": bool(bundle.get("overview_selections_available", False)),
            "overview_selections_count": len(bundle.get("overview_selections") or ()),
            "transport_version": bundle.get("transport_version"),
            "transfer_quality": bundle.get("transfer_quality"),
            "authoritative_word_facts_available": bool(
                bundle.get("authoritative_word_facts_available", False)
            ),
            "header_bindings_available": bool(bundle.get("header_bindings_available", False)),
            "ambiguous_legacy_headers": list(bundle.get("ambiguous_legacy_headers") or ()),
            "warnings": list(bundle.get("warnings") or ()),
            "zid": req_zid,
        }

    def _route_import_tsv(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")

        tsv_content, filename, resolved_zid, is_explicit_identity, lang, slug = self._parse_import_tsv_request(qs)

        from kardenwort_db import KardenwortDB
        req_zid = generate_server_zid(self.server)
        op_cfg = operation_configuration(self.server.config)
        bundle = parse_tsv_to_bundle(
            tsv_content_or_path=tsv_content,
            filename=filename,
            session_zid=resolved_zid,
            language=lang,
            slug=slug,
            config=op_cfg,
            resolved_paths=self.server.resolved_paths,
            zid=req_zid,
            allow_path=False,
        )

        db = KardenwortDB(config=op_cfg, resolved_paths=self.server.resolved_paths)
        db.run_migrations(zid=req_zid)
        created_zid = self._insert_imported_bundle(
            db,
            bundle,
            is_explicit_identity=is_explicit_identity,
            req_zid=req_zid,
        )

        self._send_json(200, self._build_import_tsv_response(bundle, created_zid, req_zid))
        return

    def _route_admin_trash(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'GET':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        self._authenticate_token(require_configured=True)
        from kardenwort_db import KardenwortDB
        db = KardenwortDB(config=operation_configuration(self.server.config), resolved_paths=self.server.resolved_paths, read_only=True)
        del_sessions = db.get_deleted_sessions()
        del_projects = db.get_deleted_projects()
        self._send_json(200, {
            "ok": True,
            "sessions": del_sessions,
            "projects": del_projects,
        })
        return

    def _route_admin_trash_restore(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)
        from kardenwort_db import KardenwortDB
        db = KardenwortDB(config=operation_configuration(self.server.config), resolved_paths=self.server.resolved_paths)

        if 'zid' in body and body['zid']:
            session_zid = str(body['zid']).strip()
            ok = db.restore_session(session_zid)
            if ok and hasattr(self.server, 'arbiter') and self.server.arbiter:
                self.server.arbiter.evict_session_cache(session_zid)
            self._send_json(200, {"ok": ok, "restored_type": "session", "zid": session_zid})
            return
        elif 'project_id' in body and body['project_id'] is not None:
            project_id = _parse_strict_int(body['project_id'], 'project_id', min_value=1)
            ok = _call_admin_db(lambda: db.restore_project(project_id))
            self._send_json(200, {"ok": ok, "restored_type": "project", "project_id": project_id})
            return
        else:
            raise StructuredError(ErrorCode.MISSING_FIELD, "Missing 'zid' or 'project_id' in restore payload")

    def _route_admin_trash_purge(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)
        older_than_days = body.get('older_than_days')
        if older_than_days is not None:
            older_than_days = _parse_strict_non_negative_float(older_than_days, 'older_than_days')

        from kardenwort_db import KardenwortDB
        db = KardenwortDB(config=operation_configuration(self.server.config), resolved_paths=self.server.resolved_paths)
        purged_zids = db.purge_deleted_sessions_returning(older_than_days=older_than_days)
        if purged_zids and hasattr(self.server, 'arbiter') and self.server.arbiter:
            self.server.arbiter.invalidate_deleted_sessions(purged_zids)
        purged_sessions = len(purged_zids)
        purged_projects = db.purge_deleted_projects(older_than_days=older_than_days)
        self._send_json(200, {
            "ok": True,
            "purged_sessions": purged_sessions,
            "purged_projects": purged_projects
        })
        return

    def _route_backup_snapshot(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)
        req_zid = generate_server_zid(self.server)
        from kardenwort_db import KardenwortDB
        db = KardenwortDB(config=operation_configuration(self.server.config), resolved_paths=self.server.resolved_paths)
        target_path = db.backup_snapshot(zid=req_zid)
        self._send_json(200, {
            "ok": True,
            "filename": target_path.name,
            "path": str(target_path),
            "bytes": target_path.stat().st_size if target_path.exists() else 0,
            "zid": req_zid
        })
        return

    def _route_backup_dump_sql(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'GET':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        self._authenticate_token(require_configured=True)
        req_zid = generate_server_zid(self.server)
        from kardenwort_db import KardenwortDB
        db = KardenwortDB(config=operation_configuration(self.server.config), resolved_paths=self.server.resolved_paths, read_only=True)
        sql_dump = db.get_sql_dump(zid=req_zid).encode('utf-8')

        self._send_bytes(
            200,
            sql_dump,
            'text/plain; charset=utf-8',
            extra_headers={'Content-Disposition': _content_disposition_attachment('kardenwort-dump.sql')},
        )
        return

    def _route_db_vacuum(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)
        req_zid = generate_server_zid(self.server)

        # The threaded HTTP server already owns this worker and its disposal.
        from kardenwort_db import KardenwortDB
        db = KardenwortDB(config=operation_configuration(self.server.config), resolved_paths=self.server.resolved_paths)
        db.vacuum(zid=req_zid)

        self._send_json(200, {
            "ok": True,
            "status": "dispatched",
            "completed": True,
            "message": "Database VACUUM and PRAGMA optimize completed",
            "zid": req_zid
        })
        return

    def _route_admin_telemetry(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'GET':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        self._authenticate_token(require_configured=True)
        req_zid = generate_server_zid(self.server)
        from kardenwort_db import KardenwortDB
        db = KardenwortDB(config=operation_configuration(self.server.config), resolved_paths=self.server.resolved_paths, read_only=True)
        db_telemetry = db.get_telemetry(zid=req_zid)

        uptime = round(time.time() - getattr(self.server, 'start_time', time.time()), 2)
        sidecar_report = self.server.supervisor.get_status_report() if hasattr(self.server, 'supervisor') else {}

        self._send_json(200, {
            "ok": True,
            "database": db_telemetry,
            "controller": {
                "port": self.server.server_port,
                "uptime_seconds": uptime
            },
            "sidecars": sidecar_report,
            "zid": req_zid
        })
        return

    def _route_shutdown(self, method: str, path: str, qs: Dict[str, List[str]], match: Any = None):
        if method != 'POST':
            raise StructuredError(ErrorCode.METHOD_NOT_ALLOWED, f"Method {method} not allowed for {path}")
        body = self._read_json_body()
        self._authenticate_token(body, require_configured=True)

        req_zid = generate_server_zid(self.server)
        self._send_json(200, {"zid": req_zid, "message": "Shutting down controller and sidecars."})

        self.server.request_shutdown()
        return



# ---------------------------------------------------------------------------
# Controller Entrypoint & Subcommand
# ---------------------------------------------------------------------------
def run_controller(args=None):
    config_path = getattr(args, 'config', None)
    config, resolved_paths, goldendict, _wordfill = load_config(config_path)

    enabled = goldendict.get('server_enabled', True)
    if not enabled:
        raise StructuredError(ErrorCode.CONFIGURATION_ERROR, "Controller is disabled in config.ini ([server] enabled = false)")

    host, port = _controller_binding(args, config, goldendict)

    server = ControllerHTTPServer((host, port), ControllerRequestHandler)
    with _controller_runtime(server):
        _initialize_controller(server, config, resolved_paths, goldendict, _wordfill, args)
        if server.supervisor.enabled:
            server.supervisor.start_background()
        startup_zid = generate_unique_zid()
        logger.info(f"Kardenwort Controller Daemon started on {host}:{server.server_port} (ZID: {startup_zid})")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            logger.info("Controller stopped by KeyboardInterrupt.")


def _controller_binding(args, config, goldendict):
    host = getattr(args, 'host', None) or goldendict.get('server_host', '127.0.0.1')
    port = getattr(args, 'port', None)
    if port is None:
        port = config.getint('server', 'controller_port', fallback=config.getint('server', 'port', fallback=goldendict.get('server_port', 18335)))
    if host not in ('127.0.0.1', 'localhost', '::1'):
        raise StructuredError(ErrorCode.CONFIGURATION_ERROR, f"Controller host must be loopback (127.0.0.1). Specified: {host}")
    return host, port


def _initialize_controller(server, config, resolved_paths, goldendict, wordfill, args):
    server.disable_nagle_algorithm = True
    server.config = config
    server.resolved_paths = resolved_paths
    server.goldendict = goldendict
    server.wordfill_cfg = wordfill
    refresh_preferences(config, resolved_paths)
    server.ui_cfg = resolve_ui_config(config)
    server.api_key, server.external_secrets = _secrets_store.resolve_controller_secrets(
        config, goldendict, resolved_paths
    )
    server.seq_counter = 0
    server.seq_lock = threading.Lock()
    server.start_time = time.time()
    server.arbiter = SessionArbiter(config, resolved_paths, wordfill_cfg=wordfill)
    server.arbiter.goldendict = goldendict
    enable_supervisor = not getattr(args, 'no_sidecars', False)
    server.supervisor = ProcessSupervisor(config, resolved_paths, enabled=enable_supervisor)


def _controller_cleanup(server):
    actions = [server.server_close, server.finish_shutdown]
    arbiter = getattr(server, 'arbiter', None)
    if arbiter is not None:
        actions.extend([arbiter.enrichment_queue.shutdown,
                        lambda: unregister_failover_callback(arbiter._on_global_failover)])
    supervisor = getattr(server, 'supervisor', None)
    if supervisor is not None:
        actions.append(supervisor.stop)
    return run_cleanup(actions)


@contextmanager
def _controller_runtime(server):
    failure = None
    try:
        yield server
    except BaseException as error:
        failure = error
        raise
    finally:
        errors = _controller_cleanup(server)
        if errors:
            if failure is not None:
                errors.insert(0, failure)
            raise BaseExceptionGroup('Controller lifecycle failed', errors)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Kardenwort Desk Central Controller Daemon")
    parser.add_argument("--host", default=None, help="Host to bind to (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="Port to bind to (default: 18335)")
    parser.add_argument("--config", default=None, help="Path to config.ini")
    parser.add_argument("--no-sidecars", action="store_true", help="Do not spawn or supervise sidecar microservices")
    cli_args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    run_controller(cli_args)
