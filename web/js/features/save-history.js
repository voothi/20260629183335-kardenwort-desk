/**
 * @file save-history.js
 * Pure, zero-DOM history transition owner for save acknowledgements,
 * NFC-normalized occurrence identity keys, rename rekeying, and collision checks.
 */
(function () {
    'use strict';

    var _SAVE_HIST_HAS_OWN = Object.prototype.hasOwnProperty;

    function saveHistGetOwn(map, key) {
        return (map && _SAVE_HIST_HAS_OWN.call(map, key)) ? map[key] : null;
    }

    function saveHistTrimDisplay(raw) {
        return raw == null ? '' : String(raw).trim();
    }

    function saveHistNormalizeLemma(raw) {
        if (raw == null) return '';
        var str = String(raw);
        var nfc = typeof str.normalize === 'function' ? str.normalize('NFC') : str;
        return nfc.trim().toLowerCase();
    }

    function saveHistIsLemmaColumn(colName, lemmaColName) {
        var low = saveHistNormalizeLemma(colName);
        if (!low) return false;
        var cfgLow = saveHistNormalizeLemma(lemmaColName || 'WordSource');
        return low === cfgLow || low === 'wordsource' || low === 'lemma';
    }

    function saveHistIsDraftCoord(sentenceIdx, tokenOrder) {
        var sEmpty = sentenceIdx === '' || sentenceIdx == null;
        var tEmpty = tokenOrder === '' || tokenOrder == null;
        return sEmpty || tEmpty;
    }

    function saveHistDeltaKey(delta) {
        if (!delta || typeof delta !== 'object') {
            throw new Error('Save history delta requires an object');
        }
        if (saveHistIsDraftCoord(delta.sentence_idx, delta.token_order)) {
            return ['draft', String(delta.row_id), String(delta.column)].join(':');
        }
        var normLemma = saveHistNormalizeLemma(delta.target_lemma);
        if (normLemma) {
            return [String(delta.sentence_idx), String(delta.token_order), normLemma, String(delta.column)].join(':');
        }
        return [String(delta.sentence_idx), String(delta.token_order), String(delta.column)].join(':');
    }

    function saveHistOccIdentity(sentenceIdx, tokenOrder, targetLemma, rowId) {
        var norm = saveHistNormalizeLemma(targetLemma);
        if (saveHistIsDraftCoord(sentenceIdx, tokenOrder)) {
            return norm ? ('draft:' + String(rowId) + ':' + norm) : ('draft:' + String(rowId));
        }
        if (norm) {
            return 'occ:' + String(sentenceIdx) + ':' + String(tokenOrder) + ':' + norm;
        }
        return 'unq:' + String(sentenceIdx) + ':' + String(tokenOrder) + ':' + String(rowId);
    }

    function saveHistReadDeleteLemma(targetLemmas, index) {
        if (!Array.isArray(targetLemmas) || !targetLemmas[index]) return '';
        return String(targetLemmas[index]);
    }

    function saveHistDeleteActionItems(action) {
        var rowIds = Array.isArray(action.rowIds) ? action.rowIds : [];
        var tokOrds = Array.isArray(action.tokenOrders) ? action.tokenOrders : [];
        var sentIdxs = Array.isArray(action.sentenceIndices) ? action.sentenceIndices : [];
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
            var delLem = saveHistReadDeleteLemma(action.targetLemmas, i);
            if (delLem) delItem.target_lemma = delLem;
            out.push(delItem);
        }
        return out;
    }

    function saveHistActionItems(action) {
        if (!action || typeof action !== 'object') return [];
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

    function saveHistApplyIntentItem(next, item, forward, newAction) {
        var key = saveHistDeltaKey(item);
        var existing = _SAVE_HIST_HAS_OWN.call(next, key) ? next[key] : null;
        var entry;
        if (!existing) {
            var descriptor = {
                row_id: item.row_id,
                token_order: item.token_order,
                sentence_idx: item.sentence_idx,
                column: item.column,
                value: item.value
            };
            if (item.target_lemma) descriptor.target_lemma = item.target_lemma;
            entry = { value: item.original, current: item.original, delta: descriptor };
        } else {
            entry = { value: existing.value, current: existing.current, delta: Object.assign({}, existing.delta) };
        }
        if (newAction && entry.current === entry.value) entry.value = item.original;
        entry.current = forward ? item.value : item.original;
        next[key] = entry;
    }

    function saveHistRecordIntent(acknowledgedValues, action, forward, newAction) {
        var next = Object.assign({}, acknowledgedValues || {});
        var items = saveHistActionItems(action);
        for (var i = 0; i < items.length; i++) {
            saveHistApplyIntentItem(next, items[i], forward, newAction);
        }
        return next;
    }

    function saveHistPendingDeltas(acknowledgedValues) {
        var out = [];
        var keys = Object.keys(acknowledgedValues || {});
        for (var i = 0; i < keys.length; i++) {
            var baseline = acknowledgedValues[keys[i]];
            if (baseline && baseline.current !== baseline.value) {
                out.push(Object.assign({}, baseline.delta, { value: baseline.current }));
            }
        }
        return out;
    }

    function saveHistExtractRenames(snapshot, lemmaColName) {
        var renames = Object.create(null);
        for (var i = 0; i < snapshot.length; i++) {
            var delta = snapshot[i];
            if (!delta || !saveHistIsLemmaColumn(delta.column, lemmaColName)) continue;
            var newDisplay = saveHistTrimDisplay(delta.value);
            var newNorm = saveHistNormalizeLemma(delta.value);
            if (!newNorm) throw new Error('Confirmed lemma rename requires a non-empty lemma');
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
            if (_SAVE_HIST_HAS_OWN.call(submitted, key)) {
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
            var entry = acknowledgedValues[keys[i]];
            if (entry && entry.delta) {
                var d = entry.delta;
                occupied[saveHistOccIdentity(d.sentence_idx, d.token_order, d.target_lemma, d.row_id)] = true;
            }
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

    function saveHistResolveSubmittedVal(submitted, baseKey, oldKey, fallback) {
        if (_SAVE_HIST_HAS_OWN.call(submitted, baseKey)) return submitted[baseKey];
        if (_SAVE_HIST_HAS_OWN.call(submitted, oldKey)) return submitted[oldKey];
        return fallback;
    }

    function saveHistBuildNextAcknowledged(acknowledgedValues, submitted, renames) {
        var next = {};
        var seen = Object.create(null);
        var oldKeys = Object.keys(acknowledgedValues);
        for (var i = 0; i < oldKeys.length; i++) {
            var oldKey = oldKeys[i];
            var entry = acknowledgedValues[oldKey];
            if (!entry || !entry.delta) continue;
            var baseKey = saveHistDeltaKey(entry.delta);
            var nextVal = saveHistResolveSubmittedVal(submitted, baseKey, oldKey, entry.value);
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
        var nextLems = [];
        var changed = false;
        for (var i = 0; i < action.rowIds.length; i++) {
            var curLem = saveHistReadDeleteLemma(action.targetLemmas, i);
            var occ = saveHistOccIdentity(action.sentenceIndices[i], action.tokenOrders[i], curLem, action.rowIds[i]);
            var rename = renames[occ];
            if (rename) {
                changed = true;
                nextLems.push(rename.toDisplay);
            } else {
                nextLems.push(curLem);
            }
        }
        if (Array.isArray(action.targetLemmas) || changed) cloned.targetLemmas = nextLems;
        return cloned;
    }

    function saveHistRetargetAction(act, renames) {
        if (!act || typeof act !== 'object') return act;
        if (act.type === 'edit') {
            var occ = saveHistOccIdentity(act.sentenceIdx, act.tokenOrder, act.targetLemma, act.rowId);
            var rename = renames[occ];
            return rename ? Object.assign({}, act, { targetLemma: rename.toDisplay }) : Object.assign({}, act);
        }
        if (act.type === 'delete') return saveHistRetargetDeleteAction(act, renames);
        return Object.assign({}, act);
    }

    function saveHistRequireAckInputs(state, snapshot) {
        if (!state || typeof state !== 'object' || !Array.isArray(snapshot)) {
            throw new Error('Save acknowledgement requires state object and snapshot array');
        }
        return {
            ack: state.acknowledgedValues || {},
            stack: Array.isArray(state.historyStack) ? state.historyStack : []
        };
    }

    function saveHistApplyAcknowledgement(state, snapshot, options) {
        var inputs = saveHistRequireAckInputs(state, snapshot);
        var lemmaCol = (options && options.lemmaColName) ? options.lemmaColName : 'WordSource';
        var renames = saveHistExtractRenames(snapshot, lemmaCol);
        var submitted = saveHistIndexSubmitted(snapshot);
        var occupied = saveHistCollectOccupiedOccs(inputs.ack, inputs.stack);
        saveHistValidateRenameTargets(renames, occupied);
        var nextAck = saveHistBuildNextAcknowledged(inputs.ack, submitted, renames);
        var nextStack = inputs.stack.map(function (act) { return saveHistRetargetAction(act, renames); });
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
        var rename = plan.renames ? plan.renames[occ] : null;
        var target = rename ? Object.assign({}, delta, { target_lemma: rename.toDisplay }) : delta;
        var entry = saveHistGetOwn(plan.acknowledgedValues, saveHistDeltaKey(target));
        return Boolean(entry && entry.current !== entry.value);
    }

    window.SaveHistory = {
        trimDisplay: saveHistTrimDisplay,
        normalizeLemma: saveHistNormalizeLemma,
        isLemmaColumn: saveHistIsLemmaColumn,
        deltaIdentity: saveHistDeltaKey,
        occIdentity: saveHistOccIdentity,
        actionItems: saveHistActionItems,
        recordIntent: saveHistRecordIntent,
        pendingDeltas: saveHistPendingDeltas,
        applySaveAcknowledgement: saveHistApplyAcknowledgement,
        hasPendingEdit: saveHistHasPendingEdit
    };
})();
