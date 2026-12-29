/**
 * @file save-history-deletions.js
 * Pure, zero-DOM deletion acknowledgement binding, strict SQLite/TSV restore-record
 * validation, Migration Rule 2 legacy-echo matching, safe record cloning, and D4
 * split-batch planning. Consumed by window.SaveHistory.
 */
(function () {
    'use strict';

    var _SHD_HAS_OWN = Object.prototype.hasOwnProperty;
    var _SHD_COORD_RE = /^[0-9]+:[0-9]+$/;
    var _SHD_NONNEG_INT_RE = /^[0-9]+$/;
    var _SHD_UNSAFE_KEY_RE = /^(?:__proto__|constructor|prototype)$/;

    function saveHistDelPlainObject(val) {
        return val !== null && typeof val === 'object' && !Array.isArray(val);
    }

    function saveHistDelOptString(val) {
        return val == null ? '' : String(val);
    }

    function saveHistDelSqliteCoordsMatch(rec, delta) {
        var s = rec.sentence_index;
        var t = rec.token_order;
        if (typeof s === 'object' || typeof t === 'object') return false;
        var coord = String(s) + ':' + String(t);
        if (!_SHD_COORD_RE.test(coord)) return false;
        return coord === String(delta.sentence_idx) + ':' + String(delta.token_order);
    }

    function saveHistDelValidSqliteRecord(rec, delta, expectedNorm, helpers) {
        if (!saveHistDelSqliteCoordsMatch(rec, delta)) return false;
        if (typeof rec.lemma !== 'string') return false;
        var norm = helpers.normalizeLemma(rec.lemma);
        return expectedNorm ? norm === expectedNorm : norm !== '';
    }

    function saveHistDelValidTsvRecord(rec, requireLemma) {
        if (requireLemma || typeof rec.row_id === 'object') return false;
        if (!_SHD_NONNEG_INT_RE.test(String(rec.row_id)) || rec.values.length === 0) return false;
        for (var i = 0; i < rec.values.length; i++) {
            if (typeof rec.values[i] !== 'string') return false;
        }
        return true;
    }

    function saveHistDelRestoreRecMatches(rec, delta, expectedNorm, requireLemma, sessionZid, helpers) {
        if (!saveHistDelPlainObject(rec)) return false;
        if (sessionZid && rec.session_zid != null && rec.session_zid !== sessionZid) return false;
        if (Array.isArray(rec.values)) return saveHistDelValidTsvRecord(rec, requireLemma);
        return saveHistDelValidSqliteRecord(rec, delta, expectedNorm, helpers);
    }

    function saveHistDelRestoreArrayValid(delta, restore, expectedNorm, legacyEcho, sessionZid, helpers) {
        if (!Array.isArray(restore)) return false;
        if (delta.value === false) return restore.length === 0;
        var badLen = legacyEcho ? restore.length !== 1 : restore.length === 0;
        if (badLen) return false;
        for (var i = 0; i < restore.length; i++) {
            if (!saveHistDelRestoreRecMatches(restore[i], delta, expectedNorm, legacyEcho, sessionZid, helpers)) {
                return false;
            }
        }
        return true;
    }

    function saveHistDelItemCoordsMatch(delta, item) {
        if (typeof item.sentence_idx === 'object' || typeof item.token_order === 'object') return false;
        if (String(item.sentence_idx) !== String(delta.sentence_idx) || String(item.token_order) !== String(delta.token_order)) {
            return false;
        }
        return item.row_id == null || (typeof item.row_id !== 'object' && String(item.row_id) === String(delta.row_id));
    }

    function saveHistDelItemHeaderMatches(delta, item) {
        if (!saveHistDelPlainObject(item)) return false;
        var col = item.column === undefined ? '_delete' : item.column;
        if (col !== '_delete' || item.value !== delta.value) return false;
        return saveHistDelItemCoordsMatch(delta, item);
    }

    function saveHistDelIsLegacyEcho(delta, origNorm, expNorm, itemNorm) {
        return delta.value === true && origNorm !== '' && expNorm !== origNorm && itemNorm === origNorm;
    }

    function saveHistDelItemMatches(delta, item, rename, sessionZid, helpers) {
        if (!saveHistDelItemHeaderMatches(delta, item)) return false;
        var origNorm = helpers.normalizeLemma(delta.target_lemma);
        var expNorm = rename ? rename.toNorm : origNorm;
        var itemNorm = helpers.normalizeLemma(item.target_lemma);
        var legacyEcho = saveHistDelIsLegacyEcho(delta, origNorm, expNorm, itemNorm);
        if (itemNorm !== expNorm && !legacyEcho) return false;
        return saveHistDelRestoreArrayValid(delta, item.restore, expNorm, legacyEcho, sessionZid, helpers);
    }

    function saveHistDelIndexReturned(returned) {
        var buckets = Object.create(null);
        for (var j = 0; j < returned.length; j++) {
            var item = returned[j];
            if (!saveHistDelPlainObject(item)) continue;
            if (typeof item.sentence_idx === 'object' || typeof item.token_order === 'object') continue;
            var key = String(item.sentence_idx) + ':' + String(item.token_order);
            if (!buckets[key]) buckets[key] = [];
            buckets[key].push(j);
        }
        return buckets;
    }

    function saveHistDelFindMatch(delta, bucket, returned, used, rename, sessionZid, helpers) {
        if (!bucket) return -1;
        var matchIdx = -1;
        for (var k = 0; k < bucket.length; k++) {
            var idx = bucket[k];
            if (!saveHistDelItemMatches(delta, returned[idx], rename, sessionZid, helpers)) continue;
            if (matchIdx !== -1 || used[idx]) throw new Error('Ambiguous or duplicate deletion acknowledgement item');
            matchIdx = idx;
        }
        return matchIdx;
    }

    function saveHistDelMatchPairs(delDeltas, returned, renames, sessionZid, helpers) {
        var buckets = saveHistDelIndexReturned(returned);
        var used = Object.create(null);
        var pairs = [];
        for (var i = 0; i < delDeltas.length; i++) {
            var delta = delDeltas[i];
            var rename = renames[helpers.occIdentity(delta.sentence_idx, delta.token_order, delta.target_lemma, delta.row_id)];
            var key = String(delta.sentence_idx) + ':' + String(delta.token_order);
            var matchIdx = saveHistDelFindMatch(delta, buckets[key], returned, used, rename, sessionZid, helpers);
            if (matchIdx === -1) throw new Error('Deletion acknowledgement item mismatch');
            used[matchIdx] = true;
            pairs.push({ delta: delta, item: returned[matchIdx], rename: rename });
        }
        return pairs;
    }

    function saveHistDelCloneRecord(rec) {
        var out = {};
        var keys = Object.keys(rec);
        for (var i = 0; i < keys.length; i++) {
            var k = keys[i];
            if (_SHD_UNSAFE_KEY_RE.test(k)) continue;
            out[k] = Array.isArray(rec[k]) ? rec[k].slice() : rec[k];
        }
        return out;
    }

    function saveHistDelAttachPair(nextAck, pair, receiptId, helpers) {
        var target = pair.rename ? Object.assign({}, pair.delta, { target_lemma: pair.rename.toDisplay }) : pair.delta;
        var key = helpers.deltaIdentity(target);
        if (!_SHD_HAS_OWN.call(nextAck, key)) {
            throw new Error('Missing history baseline for deletion acknowledgement');
        }
        var desc = nextAck[key].delta;
        delete desc.restore_receipt;
        delete desc.restore;
        if (pair.delta.value !== true) return;
        if (receiptId) {
            desc.restore_receipt = receiptId;
            return;
        }
        var cloned = [];
        for (var i = 0; i < pair.item.restore.length; i++) {
            cloned.push(saveHistDelCloneRecord(pair.item.restore[i]));
        }
        desc.restore = cloned;
    }

    function saveHistDelBindResults(snapshot, renames, nextAck, options, helpers) {
        var delDeltas = [];
        for (var i = 0; i < snapshot.length; i++) {
            if (Object(snapshot[i]).column === '_delete') delDeltas.push(snapshot[i]);
        }
        var retLen = Array.isArray(options.deletedRows) ? options.deletedRows.length : 0;
        if (retLen !== delDeltas.length) {
            throw new Error('Deletion acknowledgement count mismatch');
        }
        if (delDeltas.length === 0) return;
        var sessionZid = saveHistDelOptString(options.sessionZid);
        var pairs = saveHistDelMatchPairs(delDeltas, options.deletedRows, renames, sessionZid, helpers);
        var receiptId = saveHistDelOptString(options.receiptId);
        for (var p = 0; p < pairs.length; p++) {
            saveHistDelAttachPair(nextAck, pairs[p], receiptId, helpers);
        }
    }

    function saveHistDelDeltaOcc(delta, helpers) {
        var s = delta.target_sentence_idx == null ? delta.sentence_idx : delta.target_sentence_idx;
        return {
            sentIdx: s,
            occ: helpers.occIdentity(s, delta.token_order, delta.target_lemma, delta.row_id)
        };
    }

    function saveHistDelCollectRestoring(list, helpers) {
        var occs = Object.create(null);
        var coords = Object.create(null);
        for (var i = 0; i < list.length; i++) {
            var d = list[i];
            if (!d || d.column !== '_delete' || d.value !== false) continue;
            var info = saveHistDelDeltaOcc(d, helpers);
            occs[info.occ] = true;
            var coordKey = String(info.sentIdx) + ':' + String(d.token_order);
            if (!helpers.normalizeLemma(d.target_lemma) && _SHD_COORD_RE.test(coordKey)) {
                coords[coordKey] = true;
            }
        }
        return { occs: occs, coords: coords };
    }

    function saveHistDelIsDeferred(delta, occ, sentIdx, rest) {
        if (delta.column === '_delete') return false;
        if (rest.occs[occ]) return true;
        return Boolean(rest.coords[String(sentIdx) + ':' + String(delta.token_order)]);
    }

    function saveHistDelOrderBatch(batch) {
        var nonTrueDel = [];
        var trueDel = [];
        for (var i = 0; i < batch.length; i++) {
            var item = batch[i];
            if (item && item.column === '_delete' && item.value === true) trueDel.push(item);
            else nonTrueDel.push(item);
        }
        return trueDel.length ? nonTrueDel.concat(trueDel) : batch;
    }

    function saveHistDelPlanSaveBatch(allDeltas, onlyOccs, helpers) {
        var list = Array.isArray(allDeltas) ? allDeltas : [];
        var rest = saveHistDelCollectRestoring(list, helpers);
        var batch = [];
        var deferred = [];
        var deferredOccs = Object.create(null);
        for (var i = 0; i < list.length; i++) {
            var d = list[i];
            if (!saveHistDelPlainObject(d)) continue;
            var info = saveHistDelDeltaOcc(d, helpers);
            if (onlyOccs && !onlyOccs[info.occ]) continue;
            if (saveHistDelIsDeferred(d, info.occ, info.sentIdx, rest)) {
                deferred.push(d);
                deferredOccs[info.occ] = true;
            } else {
                batch.push(d);
            }
        }
        return {
            batch: saveHistDelOrderBatch(batch),
            deferred: deferred,
            deferredOccs: deferredOccs,
            hasDeferred: deferred.length > 0
        };
    }

    window.SaveHistoryDeletions = {
        bindDeletionResults: saveHistDelBindResults,
        planSaveBatch: saveHistDelPlanSaveBatch
    };
})();
