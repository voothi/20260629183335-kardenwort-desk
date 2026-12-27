/**
 * @file save-history.js
 * Pure, zero-DOM history transition owner for save acknowledgements,
 * NFC-normalized occurrence identity keys, rename rekeying, 1-to-1 deletion binding,
 * migration rule 2 legacy-echo recovery, and D4 split-batch planning.
 */
(function () {
    'use strict';

    var _SAVE_HIST_HAS_OWN = Object.prototype.hasOwnProperty;
    var _SAVE_HIST_COORD_RE = /^[0-9]+:[0-9]+$/;

    function saveHistNormalizeLemma(raw) {
        if (raw == null) return '';
        var str = String(raw);
        var nfc = typeof str.normalize === 'function' ? str.normalize('NFC') : str;
        return nfc.trim().toLowerCase();
    }

    function saveHistIsLemmaColumn(colName, lemmaColName) {
        var low = saveHistNormalizeLemma(colName);
        var cfg = saveHistNormalizeLemma(lemmaColName || 'WordSource');
        return Boolean(low) && [cfg, 'wordsource', 'lemma'].indexOf(low) !== -1;
    }

    function saveHistDeltaKey(delta) {
        if (Object(delta) !== delta) {
            throw new Error('Save history delta requires an object');
        }
        var coord = String(delta.sentence_idx) + ':' + String(delta.token_order);
        if (!_SAVE_HIST_COORD_RE.test(coord)) {
            return ['draft', String(delta.row_id), String(delta.column)].join(':');
        }
        var normLemma = saveHistNormalizeLemma(delta.target_lemma);
        if (normLemma) {
            return [coord, normLemma, String(delta.column)].join(':');
        }
        return [coord, String(delta.column)].join(':');
    }

    function saveHistOccIdentity(sentenceIdx, tokenOrder, targetLemma, rowId) {
        var coord = String(sentenceIdx) + ':' + String(tokenOrder);
        var norm = saveHistNormalizeLemma(targetLemma);
        if (!_SAVE_HIST_COORD_RE.test(coord)) {
            return norm ? ('draft:' + String(rowId) + ':' + norm) : ('draft:' + String(rowId));
        }
        if (norm) {
            return 'occ:' + coord + ':' + norm;
        }
        return 'unq:' + coord + ':' + String(rowId);
    }

    function saveHistDeleteActionItems(action) {
        var rowIds = action.rowIds || [];
        var tokOrds = action.tokenOrders || [];
        var sentIdxs = action.sentenceIndices || [];
        var lems = action.targetLemmas || [];
        var out = [];
        for (var i = 0; i < rowIds.length; i++) {
            var delItem = {
                row_id: rowIds[i],
                token_order: tokOrds[i],
                sentence_idx: sentIdxs[i],
                column: '_delete',
                value: true,
                original: false
            };
            if (lems[i]) delItem.target_lemma = String(lems[i]);
            out.push(delItem);
        }
        return out;
    }

    function saveHistActionItems(action) {
        if (Object(action) !== action) return [];
        if (action.type === 'edit') {
            var editItem = {
                row_id: action.rowId,
                token_order: action.tokenOrder,
                sentence_idx: action.sentenceIdx,
                column: action.column,
                value: action.newValue,
                original: action.oldValue
            };
            if (action.targetLemma) editItem.target_lemma = action.targetLemma;
            return [editItem];
        }
        return saveHistDeleteActionItems(action);
    }

    function saveHistRecordIntent(acknowledgedValues, action, forward, newAction) {
        var next = Object.assign({}, acknowledgedValues);
        var items = saveHistActionItems(action);
        for (var i = 0; i < items.length; i++) {
            var item = items[i];
            var key = saveHistDeltaKey(item);
            var entry = _SAVE_HIST_HAS_OWN.call(next, key)
                ? { value: next[key].value, current: next[key].current, delta: Object.assign({}, next[key].delta) }
                : {
                    value: item.original,
                    current: item.original,
                    delta: {
                        row_id: item.row_id,
                        token_order: item.token_order,
                        sentence_idx: item.sentence_idx,
                        column: item.column,
                        value: item.value
                    }
                };
            if (item.target_lemma) entry.delta.target_lemma = item.target_lemma;
            if (newAction && entry.current === entry.value) entry.value = item.original;
            entry.current = forward ? item.value : item.original;
            next[key] = entry;
        }
        return next;
    }

    function saveHistPendingDeltas(acknowledgedValues) {
        var out = [];
        var keys = Object.keys(acknowledgedValues || {});
        for (var i = 0; i < keys.length; i++) {
            var baseline = acknowledgedValues[keys[i]];
            if (!baseline || baseline.current === baseline.value) continue;
            var item = Object.assign({}, baseline.delta, { value: baseline.current });
            if (item.column === '_delete' && item.value === true) {
                delete item.restore;
                delete item.restore_receipt;
            }
            out.push(item);
        }
        return out;
    }

    function saveHistExtractRenames(snapshot, lemmaColName) {
        var renames = Object.create(null);
        for (var i = 0; i < snapshot.length; i++) {
            var delta = snapshot[i];
            if (!delta || !saveHistIsLemmaColumn(delta.column, lemmaColName)) continue;
            var newNorm = saveHistNormalizeLemma(delta.value);
            if (!newNorm) throw new Error('Confirmed lemma rename requires a non-empty lemma');
            var newDisplay = String(delta.value).trim();
            var fromOcc = saveHistOccIdentity(delta.sentence_idx, delta.token_order, delta.target_lemma, delta.row_id);
            if (renames[fromOcc]) throw new Error('Conflicting duplicate lemma rename in snapshot: ' + fromOcc);
            renames[fromOcc] = {
                fromOcc: fromOcc,
                destOcc: saveHistOccIdentity(delta.sentence_idx, delta.token_order, newDisplay, delta.row_id),
                toDisplay: newDisplay,
                toNorm: newNorm
            };
        }
        return renames;
    }

    function saveHistIndexSubmitted(snapshot) {
        var submitted = Object.create(null);
        for (var i = 0; i < snapshot.length; i++) {
            var delta = snapshot[i];
            if (!delta || delta.column === 'DeskSelected') continue;
            var key = saveHistDeltaKey(delta);
            if (key in submitted) {
                throw new Error('Duplicate submitted delta key in snapshot: ' + key);
            }
            submitted[key] = delta.value;
        }
        return submitted;
    }

    function saveHistCollectOccupiedOccs(acknowledgedValues, historyStack) {
        var occupied = Object.create(null);
        var keys = Object.keys(acknowledgedValues);
        for (var i = 0; i < keys.length; i++) {
            var d = Object(acknowledgedValues[keys[i]]).delta;
            if (d) occupied[saveHistOccIdentity(d.sentence_idx, d.token_order, d.target_lemma, d.row_id)] = true;
        }
        for (var h = 0; h < historyStack.length; h++) {
            var items = saveHistActionItems(historyStack[h]);
            for (var j = 0; j < items.length; j++) {
                var it = items[j];
                occupied[saveHistOccIdentity(it.sentence_idx, it.token_order, it.target_lemma, it.row_id)] = true;
            }
        }
        return occupied;
    }

    function saveHistValidateRenameTargets(renames, occupied) {
        var destSeen = Object.create(null);
        var fromKeys = Object.keys(renames);
        for (var i = 0; i < fromKeys.length; i++) {
            var fromOcc = fromKeys[i];
            var destOcc = renames[fromOcc].destOcc;
            if (destSeen[destOcc]) {
                throw new Error('Duplicate rename destination in snapshot: ' + destOcc);
            }
            destSeen[destOcc] = true;
            if (destOcc !== fromOcc && occupied[destOcc] && !renames[destOcc]) {
                throw new Error('Save acknowledgement target collision: ' + destOcc);
            }
        }
    }

    function saveHistBuildNextAcknowledged(acknowledgedValues, submitted, renames) {
        var next = {};
        var seen = Object.create(null);
        var oldKeys = Object.keys(acknowledgedValues);
        for (var i = 0; i < oldKeys.length; i++) {
            var entry = acknowledgedValues[oldKeys[i]];
            if (!entry || !entry.delta) continue;
            var baseKey = saveHistDeltaKey(entry.delta);
            var nextVal = (baseKey in submitted) ? submitted[baseKey] : entry.value;
            var occ = saveHistOccIdentity(entry.delta.sentence_idx, entry.delta.token_order, entry.delta.target_lemma, entry.delta.row_id);
            var rename = renames[occ];
            var nextDelta = Object.assign({}, entry.delta);
            if (rename) nextDelta.target_lemma = rename.toDisplay;
            var nextKey = saveHistDeltaKey(nextDelta);
            if (seen[nextKey]) throw new Error('Save acknowledgement key collision: ' + nextKey);
            seen[nextKey] = true;
            next[nextKey] = { value: nextVal, current: entry.current, delta: nextDelta };
        }
        return next;
    }

    function saveHistRetargetDeleteAction(action, renames) {
        var cloned = Object.assign({}, action);
        if (!Array.isArray(action.rowIds)) return cloned;
        var srcLems = Array.isArray(action.targetLemmas) ? action.targetLemmas : [];
        var keep = Array.isArray(action.targetLemmas);
        var nextLems = [];
        for (var i = 0; i < action.rowIds.length; i++) {
            var curLem = srcLems[i] ? String(srcLems[i]) : '';
            var occ = saveHistOccIdentity(action.sentenceIndices[i], action.tokenOrders[i], curLem, action.rowIds[i]);
            var rename = renames[occ];
            if (rename) {
                keep = true;
                curLem = rename.toDisplay;
            }
            nextLems.push(curLem);
        }
        if (keep) cloned.targetLemmas = nextLems;
        return cloned;
    }

    function saveHistRetargetAction(act, renames) {
        if (Object(act) !== act) return act;
        if (act.type === 'edit') {
            var occ = saveHistOccIdentity(act.sentenceIdx, act.tokenOrder, act.targetLemma, act.rowId);
            var rename = renames[occ];
            return rename ? Object.assign({}, act, { targetLemma: rename.toDisplay }) : Object.assign({}, act);
        }
        if (act.type === 'delete') return saveHistRetargetDeleteAction(act, renames);
        return Object.assign({}, act);
    }

    function saveHistRestoreRecMatches(rec, delta, expectedNorm, requireLemma) {
        if (Object(rec) !== rec) return false;
        var rS = rec.sentence_index == null ? delta.sentence_idx : rec.sentence_index;
        var rT = rec.token_order == null ? delta.token_order : rec.token_order;
        if ([rS, rT].join(':') !== [delta.sentence_idx, delta.token_order].join(':')) return false;
        if (!expectedNorm) return true;
        if (rec.lemma == null) return [!requireLemma, Array.isArray(rec.values)].indexOf(false) === -1;
        return saveHistNormalizeLemma(rec.lemma) === expectedNorm;
    }

    function saveHistRestoreArrayValid(delta, restore, expectedNorm, legacyEcho) {
        if (!Array.isArray(restore)) return false;
        if (delta.value === false) return restore.length === 0;
        var badLen = legacyEcho ? restore.length !== 1 : restore.length === 0;
        if (badLen) return false;
        for (var i = 0; i < restore.length; i++) {
            if (!saveHistRestoreRecMatches(restore[i], delta, expectedNorm, legacyEcho)) return false;
        }
        return true;
    }

    function saveHistDeletionItemMatches(delta, item, rename) {
        if (Object(item) !== item) return false;
        var rawRow = [item.row_id].join('');
        var itemRow = rawRow === '' ? delta.row_id : rawRow;
        var expSig = ['_delete', typeof delta.value, delta.value, delta.sentence_idx, delta.token_order, delta.row_id].join('\x00');
        var itemCol = item.column === undefined ? '_delete' : item.column;
        var itemSig = [itemCol, typeof item.value, item.value, item.sentence_idx, item.token_order, itemRow].join('\x00');
        if (itemSig !== expSig) return false;
        var origNorm = saveHistNormalizeLemma(delta.target_lemma);
        var expNorm = rename ? rename.toNorm : origNorm;
        var itemNorm = saveHistNormalizeLemma(item.target_lemma);
        var legacyEcho = [delta.value === true, origNorm !== '', expNorm !== origNorm, itemNorm === origNorm].indexOf(false) === -1;
        if ([itemNorm === expNorm, legacyEcho].indexOf(true) === -1) return false;
        return saveHistRestoreArrayValid(delta, item.restore, expNorm, legacyEcho);
    }

    function saveHistMatchDeletionPairs(delDeltas, returned, renames) {
        var used = Object.create(null);
        var pairs = [];
        for (var i = 0; i < delDeltas.length; i++) {
            var delta = delDeltas[i];
            var rename = renames[saveHistOccIdentity(delta.sentence_idx, delta.token_order, delta.target_lemma, delta.row_id)];
            var matchIdx = -1;
            for (var j = 0; j < returned.length; j++) {
                if (!saveHistDeletionItemMatches(delta, returned[j], rename)) continue;
                if (matchIdx !== -1 || used[j]) throw new Error('Ambiguous or duplicate deletion acknowledgement item');
                matchIdx = j;
            }
            if (matchIdx === -1) throw new Error('Deletion acknowledgement item mismatch');
            used[matchIdx] = true;
            pairs.push({ delta: delta, item: returned[matchIdx], rename: rename });
        }
        return pairs;
    }

    function saveHistAttachDeletionPair(nextAck, pair, receiptId) {
        var target = pair.rename ? Object.assign({}, pair.delta, { target_lemma: pair.rename.toDisplay }) : pair.delta;
        var key = saveHistDeltaKey(target);
        if (!_SAVE_HIST_HAS_OWN.call(nextAck, key)) {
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
            cloned.push(Object.assign({}, pair.item.restore[i]));
        }
        desc.restore = cloned;
    }

    function saveHistBindDeletionResults(snapshot, renames, nextAck, options) {
        var delDeltas = [];
        for (var i = 0; i < snapshot.length; i++) {
            if (Object(snapshot[i]).column === '_delete') delDeltas.push(snapshot[i]);
        }
        var retLen = Array.isArray(options.deletedRows) ? options.deletedRows.length : 0;
        if (retLen !== delDeltas.length) {
            throw new Error('Deletion acknowledgement count mismatch');
        }
        if (delDeltas.length === 0) return;
        var pairs = saveHistMatchDeletionPairs(delDeltas, options.deletedRows, renames);
        var receiptId = [options.receiptId].join('');
        for (var p = 0; p < pairs.length; p++) {
            saveHistAttachDeletionPair(nextAck, pairs[p], receiptId);
        }
    }

    function saveHistApplyAcknowledgement(state, snapshot, options) {
        if (Object(state) !== state || !Array.isArray(snapshot)) {
            throw new Error('Save acknowledgement requires state object and snapshot array');
        }
        var opts = options || {};
        var ack = state.acknowledgedValues || {};
        var stack = state.historyStack || [];
        var renames = saveHistExtractRenames(snapshot, opts.lemmaColName);
        var submitted = saveHistIndexSubmitted(snapshot);
        saveHistValidateRenameTargets(renames, saveHistCollectOccupiedOccs(ack, stack));
        var nextAck = saveHistBuildNextAcknowledged(ack, submitted, renames);
        saveHistBindDeletionResults(snapshot, renames, nextAck, opts);
        var nextStack = [];
        for (var i = 0; i < stack.length; i++) {
            nextStack.push(saveHistRetargetAction(stack[i], renames));
        }
        return {
            acknowledgedValues: nextAck,
            historyStack: nextStack,
            historyIndex: state.historyIndex,
            pendingDeltas: saveHistPendingDeltas(nextAck),
            renames: renames
        };
    }

    function saveHistHasPendingEdit(plan, delta) {
        if (!plan || !delta) return false;
        var occ = saveHistOccIdentity(delta.sentence_idx, delta.token_order, delta.target_lemma, delta.row_id);
        var rename = plan.renames && plan.renames[occ];
        var target = rename ? Object.assign({}, delta, { target_lemma: rename.toDisplay }) : delta;
        var ack = plan.acknowledgedValues || {};
        var key = saveHistDeltaKey(target);
        return _SAVE_HIST_HAS_OWN.call(ack, key) && ack[key].current !== ack[key].value;
    }

    function saveHistCollectRestoring(list) {
        var occs = Object.create(null);
        var coords = Object.create(null);
        for (var i = 0; i < list.length; i++) {
            var d = Object(list[i]);
            if ([d.column, d.value].join(':') !== '_delete:false') continue;
            var s = d.target_sentence_idx == null ? d.sentence_idx : d.target_sentence_idx;
            occs[saveHistOccIdentity(s, d.token_order, d.target_lemma, d.row_id)] = true;
            var coordKey = String(s) + ':' + String(d.token_order);
            if (!saveHistNormalizeLemma(d.target_lemma) && _SAVE_HIST_COORD_RE.test(coordKey)) {
                coords[coordKey] = true;
            }
        }
        return { occs: occs, coords: coords };
    }

    function saveHistPlanSaveBatch(allDeltas, onlyOccs) {
        var list = Array.isArray(allDeltas) ? allDeltas : [];
        var rest = saveHistCollectRestoring(list);
        var batch = [];
        var deferred = [];
        var deferredOccs = Object.create(null);
        for (var i = 0; i < list.length; i++) {
            var d = list[i];
            if (Object(d) !== d) continue;
            var s = d.target_sentence_idx == null ? d.sentence_idx : d.target_sentence_idx;
            var occ = saveHistOccIdentity(s, d.token_order, d.target_lemma, d.row_id);
            if ([Boolean(onlyOccs), !Object(onlyOccs)[occ]].indexOf(false) === -1) continue;
            var matchesRest = [Boolean(rest.occs[occ]), Boolean(rest.coords[String(s) + ':' + String(d.token_order)])].indexOf(true) !== -1;
            var blocked = [d.column !== '_delete', matchesRest].indexOf(false) === -1;
            if (blocked) {
                deferred.push(d);
                deferredOccs[occ] = true;
            } else {
                batch.push(d);
            }
        }
        return {
            batch: batch,
            deferred: deferred,
            deferredOccs: deferredOccs,
            hasDeferred: deferred.length > 0
        };
    }

    window.SaveHistory = {
        normalizeLemma: saveHistNormalizeLemma,
        isLemmaColumn: saveHistIsLemmaColumn,
        deltaIdentity: saveHistDeltaKey,
        occIdentity: saveHistOccIdentity,
        actionItems: saveHistActionItems,
        recordIntent: saveHistRecordIntent,
        pendingDeltas: saveHistPendingDeltas,
        applySaveAcknowledgement: saveHistApplyAcknowledgement,
        hasPendingEdit: saveHistHasPendingEdit,
        planSaveBatch: saveHistPlanSaveBatch
    };
})();
