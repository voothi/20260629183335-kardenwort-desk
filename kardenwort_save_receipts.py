"""SQLite transaction records for deletion-affecting browser saves."""

import hashlib
import json
import re
from dataclasses import dataclass
from time import time

from kardenwort_bundle_contracts import (
    BundleContractError,
    normalize_lemma_key,
    validate_parent_session_zid,
)


RECOVERY_SECONDS = 24 * 60 * 60
FUTURE_SECONDS = 60


class SaveReceiptError(ValueError):
    pass


def _validate_receipt_session(session):
    try:
        return validate_parent_session_zid(session)
    except BundleContractError as exc:
        raise SaveReceiptError('Invalid Save recovery identity') from exc


def _validate_receipt_identity(request_id, session):
    match = re.fullmatch(r'([0-9]{10})-[0-9a-f]{32}', request_id) if isinstance(request_id, str) else None
    if not match:
        raise SaveReceiptError('Invalid Save recovery identity')
    _validate_receipt_session(session)
    return int(match[1])


@dataclass(frozen=True)
class SaveReceipt:
    request_id: str
    session: str
    digest: str
    issued_at: int

    @classmethod
    def from_snapshot(cls, request_id, session, deltas, fingerprint, language):
        issued_at = _validate_receipt_identity(request_id, session)
        if not any(delta.get('column') == '_delete' for delta in deltas):
            raise SaveReceiptError('Save recovery requires a deletion change')
        try:
            canonical = json.dumps([session, deltas, fingerprint, language], sort_keys=True,
                                   separators=(',', ':'), allow_nan=False)
        except (ValueError, TypeError, RecursionError) as exc:
            raise SaveReceiptError('Invalid Save recovery snapshot') from exc
        return cls(request_id, session, hashlib.sha256(canonical.encode('ascii')).hexdigest(), issued_at)

    @property
    def expires_at(self):
        return self.issued_at + RECOVERY_SECONDS

    def read(self, conn):
        # Keep expired identities inadmissible after pruning even if the clock moves back.
        now = conn.execute(
            'INSERT INTO save_receipt_clock VALUES (1, ?) '
            'ON CONFLICT(singleton) DO UPDATE SET last_seen = max(last_seen, excluded.last_seen) '
            'RETURNING last_seen', (int(time()),),
        ).fetchone()[0]
        if self.expires_at <= now or self.issued_at > now + FUTURE_SECONDS:
            raise SaveReceiptError('Save recovery window is unavailable for this request')
        conn.execute('DELETE FROM save_receipts WHERE expires_at <= ?', (now,))
        row = conn.execute('SELECT * FROM save_receipts WHERE request_id = ?', (self.request_id,)).fetchone()
        if row is not None and (row['session_zid'] != self.session or row['digest'] != self.digest):
            raise SaveReceiptError('Save recovery identity does not match the original request')
        return row

    def store(self, conn, outcome):
        conn.execute(
            'INSERT INTO save_receipts VALUES (?, ?, ?, ?, ?)',
            (self.request_id, self.session, self.digest, self.expires_at,
             json.dumps(outcome) if outcome is not None else None),
        )

    def resolve(self, conn):
        row = self.read(conn)
        if row is None:
            self.store(conn, None)
        if row is None or row['outcome'] is None:
            return {'status': 'uncommitted'}
        return {'status': 'committed', 'result': json.loads(row['outcome'])}


def _norm_lemma_opt(value):
    clean = normalize_lemma_key(value)
    return clean or None


def _record_matches_target(record, sentence, token, norm_target):
    if record['sentence_index'] != sentence or record['token_order'] != token:
        return False
    return not norm_target or _norm_lemma_opt(record.get('lemma')) == norm_target


def _outcome_deleted_rows(row):
    if row is None or row['outcome'] is None:
        return []
    return json.loads(row['outcome'])['deleted_rows']


def _matching_receipt_records(row, sentence, token, norm_target):
    matched = []
    for delta in _outcome_deleted_rows(row):
        if not delta['value']:
            continue
        for record in delta['restore']:
            if _record_matches_target(record, sentence, token, norm_target):
                matched.append(record)
    return matched


def _has_conflicting_existing_word(conn, session, sentence, token, records, norm_target):
    existing = conn.execute(
        'SELECT lemma FROM words WHERE session_zid = ? AND sentence_index = ? AND token_order = ?',
        (session, sentence, token),
    ).fetchall()
    if not existing:
        return False
    if not norm_target:
        return True
    existing_lemmas = {_norm_lemma_opt(item['lemma']) for item in existing}
    record_lemmas = {_norm_lemma_opt(rec.get('lemma')) for rec in records}
    return bool(existing_lemmas & record_lemmas)


def restoration_records(conn, session, request_id, sentence, token, target_lemma=None):
    if not isinstance(request_id, str) or not re.fullmatch(r'[0-9]{10}-[0-9a-f]{32}', request_id):
        raise SaveReceiptError('Invalid Delete restoration receipt identity')
    _validate_receipt_session(session)
    norm_target = _norm_lemma_opt(target_lemma)
    row = conn.execute(
        'SELECT outcome FROM save_receipts WHERE request_id = ? AND session_zid = ? '
        'AND expires_at > (SELECT last_seen FROM save_receipt_clock WHERE singleton = 1)',
        (request_id, session),
    ).fetchone()
    records = _matching_receipt_records(row, sentence, token, norm_target)
    if not records:
        raise SaveReceiptError('No matching committed Delete to restore')
    if _has_conflicting_existing_word(conn, session, sentence, token, records, norm_target):
        raise SaveReceiptError('The deleted occurrence has been replaced by another writer')
    return records
