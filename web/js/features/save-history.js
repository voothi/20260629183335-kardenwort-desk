/**
 * @file save-history.js
 * Pure, zero-DOM history transition facade for save acknowledgements,
 * scoped rejection transitions (D6), strict Unicode/value validation (D1/D2/D8),
 * ordinary-save recovery classification (D7), NFC-normalized occurrence identity keys,
 * rename rekeying, and delegation to window.SaveHistoryDeletions.
 */
(function () {
    'use strict';

    var _SAVE_HIST_HAS_OWN = Object.prototype.hasOwnProperty;
    var _SAVE_HIST_COORD_RE = /^[0-9]+:[0-9]+$/;
    var _SAVE_HIST_POS_INT_RE = /^[1-9][0-9]*$/;
    var _SAVE_HIST_BOUNDARY_WS_RE = /^[\s\u0085\ufeff]+|[\s\u0085\ufeff]+$/g;
    var _SAVE_HIST_SEL_TOKENS = { '0': true, '1': true, 'false': true, 'true': true };
    var _SAVE_HIST_DUP_COORD_RE = /Duplicate occurrence coordinate \((\d+),\s*(\d+),\s*'([^']*)'\)/i;
    var _SAVE_HIST_FIELD_RE = /Field '([^']+)'/i;
    var _SAVE_HIST_STALE_RE = /contradictory|conflicting word id|does not belong|not found|row_stale|stale/i;

    function saveHistRequireDeletions() {
        var mod = window.SaveHistoryDeletions;
        if (!mod || typeof mod.bindDeletionResults !== 'function' || typeof mod.planSaveBatch !== 'function') {
            throw new Error('SaveHistoryDeletions module is required');
        }
        return mod;
    }

    function saveHistTrimLemmaDisplay(raw) {
        if (typeof raw !== 'string') return '';
        return raw.replace(_SAVE_HIST_BOUNDARY_WS_RE, '');
    }

    function saveHistNormalizeLemma(raw) {
        if (raw == null) return '';
        var str = String(raw);
        var nfc = typeof str.normalize === 'function' ? str.normalize('NFC') : str;
        return nfc.replace(_SAVE_HIST_BOUNDARY_WS_RE, '').toLowerCase();
    }

    function saveHistParsePositiveInt(val) {
        if (typeof val === 'number') {
            return (Number.isInteger(val) && val >= 1) ? val : null;
        }
        if (typeof val === 'string') {
            var clean = val.trim();
            return _SAVE_HIST_POS_INT_RE.test(clean) ? Number(clean) : null;
        }
        return null;
    }

    function saveHistIsLemmaColumn(colName, lemmaColName) {
        var low = saveHistNormalizeLemma(colName);
        var cfg = saveHistNormalizeLemma(lemmaColName || 'WordSource');
        return Boolean(low) && (low === cfg || low === 'wordsource' || low === 'lemma');
    }

    function saveHistValidateLemmaValue(raw) {
        if (typeof raw !== 'string') {
            return { ok: false, value: '', message: 'Lemma must be a non-empty text value.' };
        }
        var trimmed = saveHistTrimLemmaDisplay(raw);
        if (!saveHistNormalizeLemma(trimmed)) {
            return { ok: false, value: '', message: 'Lemma cannot be empty or whitespace. Enter a word or press Escape to cancel.' };
        }
        return { ok: true, value: trimmed, message: '' };
    }

    function saveHistValidSelectionValue(raw) {
        if (typeof raw === 'boolean') return true;
        if (typeof raw === 'number') return raw === 0 || raw === 1;
        if (typeof raw !== 'string') return false;
        if (raw === '') return true;
        return Boolean(_SAVE_HIST_SEL_TOKENS[saveHistTrimLemmaDisplay(raw).toLowerCase()]);
    }

    function saveHistValidateSingleDelta(delta, lemmaColName) {
        if (!delta || typeof delta !== 'object') return 'Malformed Save delta object.';
        var col = String(delta.column || '');
        if (col === '_delete') {
            return typeof delta.value === 'boolean' ? '' : 'Invalid deletion flag.';
        }
        if (col === 'DeskSelected') {
            return saveHistValidSelectionValue(delta.value) ? '' : 'Invalid selection value for DeskSelected.';
        }
        if (saveHistIsLemmaColumn(col, lemmaColName)) {
            var lemCheck = saveHistValidateLemmaValue(delta.value);
            return lemCheck.ok ? '' : (col + ': ' + lemCheck.message);
        }
        return typeof delta.value === 'string' ? '' : (col + ': value must be text.');
    }

    function saveHistValidateOutgoingBatch(batch, lemmaColName) {
        if (!Array.isArray(batch)) throw new Error('Save batch must be an array.');
        for (var i = 0; i < batch.length; i++) {
            var err = saveHistValidateSingleDelta(batch[i], lemmaColName);
            if (err) throw new Error(err);
        }
        return true;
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

    function saveHistBuildDeleteItem(action, idx) {
        var delItem = {
            row_id: action.rowIds[idx],
            token_order: (action.tokenOrders || [])[idx],
            sentence_idx: (action.sentenceIndices || [])[idx],
            column: '_delete',
            value: true,
            original: false
        };
        var lem = (action.targetLemmas || [])[idx];
        if (lem) delItem.target_lemma = String(lem);
        var wid = saveHistParsePositiveInt((action.wordIds || [])[idx]);
        if (wid !== null) delItem.word_id = wid;
        return delItem;
    }

    function saveHistDeleteActionItems(action) {
        var rowIds = action.rowIds || [];
        var out = [];
        for (var i = 0; i < rowIds.length; i++) {
            out.push(saveHistBuildDeleteItem(action, i));
        }
        return out;
    }

    function saveHistBuildEditItem(action) {
        var editItem = {
            row_id: action.rowId,
            token_order: action.tokenOrder,
            sentence_idx: action.sentenceIdx,
            column: action.column,
            value: action.newValue,
            original: action.oldValue
        };
        if (action.targetLemma) editItem.target_lemma = action.targetLemma;
        var wid = saveHistParsePositiveInt(action.wordId);
        if (wid !== null) editItem.word_id = wid;
        return editItem;
    }

    function saveHistActionItems(action) {
        if (Object(action) !== action) return [];
        if (action.type === 'edit') return [saveHistBuildEditItem(action)];
        return saveHistDeleteActionItems(action);
    }

    function saveHistCloneOrInitEntry(next, key, item) {
        if (_SAVE_HIST_HAS_OWN.call(next, key)) {
            return { value: next[key].value, current: next[key].current, delta: Object.assign({}, next[key].delta) };
        }
        return {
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
    }

    function saveHistApplyItemMetadata(entry, item) {
        if (item.target_lemma) entry.delta.target_lemma = item.target_lemma;
        var wid = saveHistParsePositiveInt(item.word_id);
        if (wid !== null) entry.delta.word_id = wid;
    }

    function saveHistRecordIntent(acknowledgedValues, action, forward, newAction) {
        var next = Object.assign({}, acknowledgedValues);
        var items = saveHistActionItems(action);
        for (var i = 0; i < items.length; i++) {
            var item = items[i];
            var key = saveHistDeltaKey(item);
            var entry = saveHistCloneOrInitEntry(next, key, item);
            saveHistApplyItemMetadata(entry, item);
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

    function saveHistParseRenameDisplay(raw) {
        if (typeof raw !== 'string') {
            throw new Error('Confirmed lemma rename requires a string lemma');
        }
        var display = saveHistTrimLemmaDisplay(raw);
        var norm = saveHistNormalizeLemma(display);
        if (!norm) throw new Error('Confirmed lemma rename requires a non-empty lemma');
        return { display: display, norm: norm };
    }

    function saveHistExtractRenames(snapshot, lemmaColName) {
        var renames = Object.create(null);
        for (var i = 0; i < snapshot.length; i++) {
            var delta = snapshot[i];
            if (!delta || !saveHistIsLemmaColumn(delta.column, lemmaColName)) continue;
            var parsed = saveHistParseRenameDisplay(delta.value);
            var fromOcc = saveHistOccIdentity(delta.sentence_idx, delta.token_order, delta.target_lemma, delta.row_id);
            if (renames[fromOcc]) throw new Error('Conflicting duplicate lemma rename in snapshot: ' + fromOcc);
            renames[fromOcc] = {
                fromOcc: fromOcc,
                destOcc: saveHistOccIdentity(delta.sentence_idx, delta.token_order, parsed.display, delta.row_id),
                toDisplay: parsed.display,
                toNorm: parsed.norm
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

    function saveHistBuildNextEntry(entry, submitted, renames, lemmaColName) {
        var baseKey = saveHistDeltaKey(entry.delta);
        var isSubmitted = baseKey in submitted;
        var nextVal = isSubmitted ? submitted[baseKey] : entry.value;
        var nextCur = entry.current;
        var occ = saveHistOccIdentity(entry.delta.sentence_idx, entry.delta.token_order, entry.delta.target_lemma, entry.delta.row_id);
        var rename = renames[occ];
        var nextDelta = Object.assign({}, entry.delta);
        if (rename) {
            nextDelta.target_lemma = rename.toDisplay;
            if (isSubmitted && saveHistIsLemmaColumn(entry.delta.column, lemmaColName)) {
                if (nextCur === nextVal) nextCur = rename.toDisplay;
                nextVal = rename.toDisplay;
            }
        }
        return { key: saveHistDeltaKey(nextDelta), value: nextVal, current: nextCur, delta: nextDelta };
    }

    function saveHistBuildNextAcknowledged(acknowledgedValues, submitted, renames, lemmaColName) {
        var next = {};
        var seen = Object.create(null);
        var oldKeys = Object.keys(acknowledgedValues);
        for (var i = 0; i < oldKeys.length; i++) {
            var entry = acknowledgedValues[oldKeys[i]];
            if (!entry || !entry.delta) continue;
            var built = saveHistBuildNextEntry(entry, submitted, renames, lemmaColName);
            if (seen[built.key]) throw new Error('Save acknowledgement key collision: ' + built.key);
            seen[built.key] = true;
            next[built.key] = { value: built.value, current: built.current, delta: built.delta };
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

    function saveHistRetargetEditAction(act, renames, lemmaColName) {
        var occ = saveHistOccIdentity(act.sentenceIdx, act.tokenOrder, act.targetLemma, act.rowId);
        var rename = renames[occ];
        if (!rename) return Object.assign({}, act);
        var out = Object.assign({}, act, { targetLemma: rename.toDisplay });
        if (saveHistIsLemmaColumn(act.column, lemmaColName) && saveHistTrimLemmaDisplay(act.newValue) === rename.toDisplay) {
            out.newValue = rename.toDisplay;
        }
        return out;
    }

    function saveHistRetargetAction(act, renames, lemmaColName) {
        if (Object(act) !== act) return act;
        if (act.type === 'edit') return saveHistRetargetEditAction(act, renames, lemmaColName);
        if (act.type === 'delete') return saveHistRetargetDeleteAction(act, renames);
        return Object.assign({}, act);
    }

    function saveHistCloneAckMap(ack) {
        var out = {};
        var keys = Object.keys(ack || {});
        for (var i = 0; i < keys.length; i++) {
            var e = ack[keys[i]];
            if (e && e.delta) out[keys[i]] = { value: e.value, current: e.current, delta: Object.assign({}, e.delta) };
        }
        return out;
    }

    function saveHistCloneStack(stack) {
        var out = [];
        for (var i = 0; i < (stack || []).length; i++) {
            out.push(Object(stack[i]) === stack[i] ? Object.assign({}, stack[i]) : stack[i]);
        }
        return out;
    }

    function saveHistIsOrdinaryEditDelta(delta) {
        return Boolean(delta && typeof delta === 'object' && delta.column !== 'DeskSelected' && delta.column !== '_delete');
    }

    function saveHistFilterOrdinaryEdits(list) {
        var out = [];
        for (var i = 0; i < (list || []).length; i++) {
            if (saveHistIsOrdinaryEditDelta(list[i])) out.push(list[i]);
        }
        return out;
    }

    function saveHistResolveRejectedTargets(snapshot, options) {
        if (Array.isArray(options.rejectedDeltas)) {
            return saveHistFilterOrdinaryEdits(options.rejectedDeltas);
        }
        var edits = saveHistFilterOrdinaryEdits(snapshot);
        return edits.length === 1 ? edits : [];
    }

    function saveHistEditActionMatchesKey(act, targetKey) {
        if (!act || act.type !== 'edit') return false;
        var items = saveHistActionItems(act);
        return items.length === 1 && saveHistDeltaKey(items[0]) === targetKey;
    }

    function saveHistFindRejectedAnchor(stack, targetKey, submittedVal, maxIdx) {
        var limit = Math.min(maxIdx, stack.length - 1);
        for (var i = limit; i >= 0; i--) {
            if (saveHistEditActionMatchesKey(stack[i], targetKey) && stack[i].newValue === submittedVal) {
                return i;
            }
        }
        return -1;
    }

    function saveHistCollectRejectedIndices(stack, targetKey, baselineVal, anchorIdx) {
        var indices = [anchorIdx];
        if (stack[anchorIdx].oldValue === baselineVal) return indices;
        for (var i = anchorIdx - 1; i >= 0; i--) {
            if (!saveHistEditActionMatchesKey(stack[i], targetKey)) continue;
            if (stack[i].newValue === baselineVal) break;
            indices.push(i);
            if (stack[i].oldValue === baselineVal) break;
        }
        return indices;
    }

    function saveHistRebaseLaterEdits(stack, targetKey, subIdx, curIndex, fallbackOldVal) {
        var rebased = false;
        var hasLaterActive = false;
        for (var i = subIdx + 1; i < stack.length; i++) {
            if (!saveHistEditActionMatchesKey(stack[i], targetKey)) continue;
            if (!rebased) {
                stack[i] = Object.assign({}, stack[i], { oldValue: fallbackOldVal });
                rebased = true;
            }
            if (i <= curIndex) hasLaterActive = true;
        }
        return hasLaterActive;
    }

    function saveHistSpliceIndices(stack, indices, curIndex) {
        var nextIdx = curIndex;
        for (var i = 0; i < indices.length; i++) {
            var pos = indices[i];
            stack.splice(pos, 1);
            if (pos <= nextIdx) nextIdx -= 1;
        }
        return nextIdx;
    }

    function saveHistRejectSingleDelta(nextAck, nextStack, curIndex, delta, subIdx) {
        var key = saveHistDeltaKey(delta);
        var baseline = _SAVE_HIST_HAS_OWN.call(nextAck, key) ? nextAck[key] : null;
        if (!baseline) return { historyIndex: curIndex, subIdx: subIdx, reverted: false };
        var anchor = saveHistFindRejectedAnchor(nextStack, key, delta.value, subIdx);
        var nextCurIdx = curIndex;
        var nextSubIdx = subIdx;
        var hasLaterActive = false;
        if (anchor !== -1) {
            var remIndices = saveHistCollectRejectedIndices(nextStack, key, baseline.value, anchor);
            var oldestRemoved = remIndices[remIndices.length - 1];
            hasLaterActive = saveHistRebaseLaterEdits(nextStack, key, subIdx, curIndex, nextStack[oldestRemoved].oldValue);
            nextCurIdx = saveHistSpliceIndices(nextStack, remIndices, curIndex);
            nextSubIdx = subIdx - remIndices.length;
        } else {
            hasLaterActive = saveHistRebaseLaterEdits(nextStack, key, subIdx, curIndex, baseline.value);
        }
        if (!hasLaterActive) {
            nextAck[key].current = baseline.value;
        }
        return { historyIndex: nextCurIdx, subIdx: nextSubIdx, reverted: !hasLaterActive };
    }

    function saveHistBuildRetained(snapshot, revertedKeys) {
        var retained = [];
        for (var i = 0; i < snapshot.length; i++) {
            var d = snapshot[i];
            if (!d || !revertedKeys[saveHistDeltaKey(d)]) retained.push(d);
        }
        return retained;
    }

    function saveHistApplyRejection(state, snapshot, options) {
        if (Object(state) !== state || !Array.isArray(snapshot)) {
            throw new Error('Save rejection requires state object and snapshot array');
        }
        var opts = options || {};
        var nextAck = saveHistCloneAckMap(state.acknowledgedValues);
        var nextStack = saveHistCloneStack(state.historyStack);
        var curIndex = typeof state.historyIndex === 'number' ? state.historyIndex : -1;
        var subIdx = typeof opts.submittedHistoryIndex === 'number' ? opts.submittedHistoryIndex : curIndex;
        var targets = saveHistResolveRejectedTargets(snapshot, opts);
        var revertedDeltas = [];
        var revertedKeys = Object.create(null);
        for (var i = 0; i < targets.length; i++) {
            var step = saveHistRejectSingleDelta(nextAck, nextStack, curIndex, targets[i], subIdx);
            curIndex = step.historyIndex;
            subIdx = step.subIdx;
            if (step.reverted) {
                revertedDeltas.push(targets[i]);
                revertedKeys[saveHistDeltaKey(targets[i])] = true;
            }
        }
        return {
            acknowledgedValues: nextAck,
            historyStack: nextStack,
            historyIndex: curIndex,
            pendingDeltas: saveHistPendingDeltas(nextAck),
            revertedDeltas: revertedDeltas,
            retainedDeltas: saveHistBuildRetained(snapshot, revertedKeys)
        };
    }

    function saveHistMatchByDetails(edits, details) {
        if (!details || !details.conflict_field) return [];
        var targetCol = String(details.conflict_field).toLowerCase();
        var matches = [];
        for (var i = 0; i < edits.length; i++) {
            var d = edits[i];
            if (String(d.column || '').toLowerCase() !== targetCol) continue;
            if (details.word_id != null && d.word_id != null && Number(d.word_id) !== Number(details.word_id)) continue;
            matches.push(d);
        }
        return matches;
    }

    function saveHistMatchByDupCoordMessage(edits, msg, lemmaColName) {
        var m = _SAVE_HIST_DUP_COORD_RE.exec(msg);
        if (!m) return [];
        var normLem = saveHistNormalizeLemma(m[3]);
        var matches = [];
        for (var i = 0; i < edits.length; i++) {
            var d = edits[i];
            if (!saveHistIsLemmaColumn(d.column, lemmaColName)) continue;
            if (String(d.sentence_idx) === m[1] && String(d.token_order) === m[2] && saveHistNormalizeLemma(d.value) === normLem) {
                matches.push(d);
            }
        }
        return matches;
    }

    function saveHistMatchSingleLemmaOrField(edits, msg, lemmaColName) {
        if (/collision|duplicate occurrence|lemma|cycle/i.test(msg)) {
            var lemEdits = edits.filter(function (d) { return saveHistIsLemmaColumn(d.column, lemmaColName); });
            if (lemEdits.length === 1) return lemEdits;
        }
        var fm = _SAVE_HIST_FIELD_RE.exec(msg);
        if (fm) {
            var colLow = fm[1].toLowerCase();
            var colEdits = edits.filter(function (d) { return String(d.column || '').toLowerCase() === colLow; });
            if (colEdits.length === 1) return colEdits;
        }
        return [];
    }

    function saveHistIdentifyRejectedDeltas(snapshot, errorData, lemmaColName) {
        var edits = saveHistFilterOrdinaryEdits(snapshot);
        if (edits.length <= 1) return edits;
        var err = errorData || {};
        var byDetails = saveHistMatchByDetails(edits, err.details);
        if (byDetails.length > 0) return byDetails;
        var msg = String(err.message || err.error || '');
        var byDup = saveHistMatchByDupCoordMessage(edits, msg, lemmaColName);
        if (byDup.length > 0) return byDup;
        var byField = saveHistMatchSingleLemmaOrField(edits, msg, lemmaColName);
        return byField.length > 0 ? byField : null;
    }

    function saveHistIsStaleOrConflictRejection(status, errorData) {
        if (status === 404 || status === 409) return true;
        var err = errorData || {};
        if (err.error_code === 'ROW_STALE' || err.error_code === 'ROW_BUSY' || err.error_code === 'NOT_FOUND') {
            return true;
        }
        return _SAVE_HIST_STALE_RE.test(String(err.message || err.error || ''));
    }

    function saveHistFormatConflictFeedback(errorData) {
        var err = errorData || {};
        var details = err.details || (err.data && err.data.details);
        if (!details || !_SAVE_HIST_HAS_OWN.call(details, 'current_value')) return '';
        if (details.current_value === undefined || details.current_value === null) return '';
        var field = details.conflict_field ? String(details.conflict_field) : 'field';
        var rawCur = String(details.current_value);
        var shown = rawCur === '' ? '(empty)' : ('"' + rawCur + '"');
        return 'Conflict on ' + field + ': current value is ' + shown + '. Your draft is retained; reload or review before saving.';
    }

    function saveHistEnrichSingleDelta(delta, acknowledgedValues, lemmaColName) {
        var copy = Object.assign({}, delta);
        if (!saveHistIsOrdinaryEditDelta(copy)) return copy;
        var key = saveHistDeltaKey(copy);
        var base = acknowledgedValues && _SAVE_HIST_HAS_OWN.call(acknowledgedValues, key) ? acknowledgedValues[key] : null;
        if (!base) return copy;
        if (copy.expected_value === undefined && typeof base.value === 'string') {
            copy.expected_value = saveHistIsLemmaColumn(copy.column, lemmaColName)
                ? saveHistTrimLemmaDisplay(base.value)
                : base.value;
        }
        if (copy.word_id === undefined && base.delta && base.delta.word_id !== undefined) {
            copy.word_id = base.delta.word_id;
        }
        return copy;
    }

    function saveHistEnrichWireDeltas(deltas, acknowledgedValues, lemmaColName) {
        var out = [];
        for (var i = 0; i < (deltas || []).length; i++) {
            out.push(saveHistEnrichSingleDelta(deltas[i], acknowledgedValues, lemmaColName));
        }
        return out;
    }

    function saveHistRowsArray(rowsObj) {
        if (!rowsObj || typeof rowsObj !== 'object') return [];
        var out = [];
        var keys = Object.keys(rowsObj);
        for (var i = 0; i < keys.length; i++) {
            if (rowsObj[keys[i]] && typeof rowsObj[keys[i]] === 'object') out.push(rowsObj[keys[i]]);
        }
        return out;
    }

    var _SAVE_HIST_RECOVERY_FIELD_MAP = {
        worddestination: ['trans'],
        word_translation: ['trans'],
        wordsourceinflectedform: ['inflected'],
        inflected: ['inflected'],
        wordsourceipa: ['ipa'],
        ipa: ['ipa'],
        wordsourcemorphologyai: ['morphology', 'morph'],
        morphology: ['morphology', 'morph'],
        morph: ['morphology', 'morph'],
        wordsourcepos: ['pos'],
        pos: ['pos'],
        wordsourcegender: ['gender'],
        gender: ['gender']
    };

    function saveHistRowMatchesCoord(row, delta) {
        return String(row.sentence_idx) === String(delta.sentence_idx) &&
            String(row.token_order) === String(delta.token_order);
    }

    function saveHistFindRecoveryRow(rowsList, delta) {
        var wid = saveHistParsePositiveInt(delta.word_id);
        var matches = [];
        for (var i = 0; i < rowsList.length; i++) {
            var r = rowsList[i];
            if (wid !== null) {
                if (saveHistParsePositiveInt(r.word_id) === wid) return r;
            } else if (saveHistRowMatchesCoord(r, delta)) {
                matches.push(r);
            }
        }
        return matches.length === 1 ? matches[0] : null;
    }

    function saveHistReadRecoveryField(row, colName, lemmaColName) {
        if (saveHistIsLemmaColumn(colName, lemmaColName)) return String(row.lemma || '');
        var keys = _SAVE_HIST_RECOVERY_FIELD_MAP[String(colName || '').trim().toLowerCase()];
        if (!keys) return null;
        for (var i = 0; i < keys.length; i++) {
            if (row[keys[i]] !== undefined && row[keys[i]] !== null) return String(row[keys[i]]);
        }
        return '';
    }

    function saveHistRecoveryValuesEqual(actualVal, expectedVal, colName, lemmaColName) {
        if (actualVal === null || expectedVal === undefined) return false;
        if (saveHistIsLemmaColumn(colName, lemmaColName)) {
            return saveHistNormalizeLemma(actualVal) === saveHistNormalizeLemma(expectedVal);
        }
        return String(actualVal) === String(expectedVal);
    }

    function saveHistAllEditsMatchRows(edits, rowsList, lemmaColName, checkBaseline) {
        for (var i = 0; i < edits.length; i++) {
            var d = edits[i];
            var row = saveHistFindRecoveryRow(rowsList, d);
            if (!row) return false;
            var actual = saveHistReadRecoveryField(row, d.column, lemmaColName);
            var expected = checkBaseline
                ? (d.expected_value !== undefined ? d.expected_value : d.target_lemma)
                : d.value;
            if (!saveHistRecoveryValuesEqual(actual, expected, d.column, lemmaColName)) return false;
        }
        return true;
    }

    function saveHistRecoverySeqInFlight(data, seq) {
        return Array.isArray(data.client_in_flight_save_seqs) && data.client_in_flight_save_seqs.indexOf(seq) !== -1;
    }

    function saveHistRecoveryPayloadValid(pending, response) {
        if (!response || !response.ok) return null;
        var outer = response.data || {};
        var data = outer.data || outer;
        if (!data || data.error_code || data.status === 'error') return null;
        if (data.session_zid !== pending.session || !data.rows) return null;
        return data;
    }

    function saveHistClassifySettledSeq(data, pending) {
        var edits = saveHistFilterOrdinaryEdits(pending.snapshot);
        var rowsList = saveHistRowsArray(data.rows);
        if (data.client_last_save_seq === pending.clientSaveSeq && saveHistAllEditsMatchRows(edits, rowsList, pending.lemmaColName, false)) {
            return { outcome: 'committed', fingerprint: data.fingerprint || '' };
        }
        if (data.client_last_save_seq < pending.clientSaveSeq && saveHistAllEditsMatchRows(edits, rowsList, pending.lemmaColName, true)) {
            return { outcome: 'uncommitted', fingerprint: data.fingerprint || '' };
        }
        return { outcome: 'ambiguous', reason: 'Durable state diverged from the unresolved Save; review or reload before saving.' };
    }

    function saveHistClassifyOrdinaryRecovery(pending, response) {
        var data = saveHistRecoveryPayloadValid(pending, response);
        if (!data) return { outcome: 'ambiguous', reason: 'Authoritative session status is unavailable; drafts retained.' };
        if (saveHistRecoverySeqInFlight(data, pending.clientSaveSeq)) {
            return { outcome: 'ambiguous', reason: 'Previous Save is still in flight; try Save again shortly.' };
        }
        if (typeof data.client_last_save_seq !== 'number') {
            return { outcome: 'ambiguous', reason: 'Cannot confirm whether previous Save committed; reload or retry check.' };
        }
        return saveHistClassifySettledSeq(data, pending);
    }

    var _SAVE_HIST_HELPERS = {
        normalizeLemma: saveHistNormalizeLemma,
        deltaIdentity: saveHistDeltaKey,
        occIdentity: saveHistOccIdentity
    };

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
        var nextAck = saveHistBuildNextAcknowledged(ack, submitted, renames, opts.lemmaColName);
        saveHistRequireDeletions().bindDeletionResults(snapshot, renames, nextAck, opts, _SAVE_HIST_HELPERS);
        var nextStack = [];
        for (var i = 0; i < stack.length; i++) {
            nextStack.push(saveHistRetargetAction(stack[i], renames, opts.lemmaColName));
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

    function saveHistPlanSaveBatch(allDeltas, onlyOccs) {
        return saveHistRequireDeletions().planSaveBatch(allDeltas, onlyOccs, _SAVE_HIST_HELPERS);
    }

    var _SAVE_HIST_STATIC_COL_META = {
        wordsourceipa: { wordKey: 'ipa', appKeys: ['ipa', 'WordSourceIPA'], occKey: null, colClass: 'col-ipa', aliases: ['WordSourceIPA', 'WordSourceIpaAI', 'WordSourceIpa', 'ipa'] },
        wordsourceipaai: { wordKey: 'ipa', appKeys: ['ipa', 'WordSourceIPA'], occKey: null, colClass: 'col-ipa', aliases: ['WordSourceIPA', 'WordSourceIpaAI', 'WordSourceIpa', 'ipa'] },
        ipa: { wordKey: 'ipa', appKeys: ['ipa', 'WordSourceIPA'], occKey: null, colClass: 'col-ipa', aliases: ['WordSourceIPA', 'WordSourceIpaAI', 'WordSourceIpa', 'ipa'] },
        wordsourcemorphologyai: { wordKey: 'morphology', appKeys: ['morphology', 'morph', 'WordSourceMorphologyAI'], occKey: 'morph', colClass: 'col-morphology', aliases: ['WordSourceMorphologyAI', 'WordSourceMorphology', 'morphology'] },
        wordsourcemorphology: { wordKey: 'morphology', appKeys: ['morphology', 'morph', 'WordSourceMorphologyAI'], occKey: 'morph', colClass: 'col-morphology', aliases: ['WordSourceMorphologyAI', 'WordSourceMorphology', 'morphology'] },
        morphology: { wordKey: 'morphology', appKeys: ['morphology', 'morph', 'WordSourceMorphologyAI'], occKey: 'morph', colClass: 'col-morphology', aliases: ['WordSourceMorphologyAI', 'WordSourceMorphology', 'morphology'] },
        morph: { wordKey: 'morphology', appKeys: ['morphology', 'morph', 'WordSourceMorphologyAI'], occKey: 'morph', colClass: 'col-morphology', aliases: ['WordSourceMorphologyAI', 'WordSourceMorphology', 'morphology'] },
        wordsourcepos: { wordKey: 'pos', appKeys: ['pos', 'WordSourcePOS'], occKey: 'pos', colClass: 'col-pos', aliases: ['WordSourcePOS', 'pos'] },
        pos: { wordKey: 'pos', appKeys: ['pos', 'WordSourcePOS'], occKey: 'pos', colClass: 'col-pos', aliases: ['WordSourcePOS', 'pos'] },
        wordsourcegender: { wordKey: 'gender', appKeys: ['gender', 'WordSourceGender'], occKey: null, colClass: 'col-gender', aliases: ['WordSourceGender', 'gender'] },
        gender: { wordKey: 'gender', appKeys: ['gender', 'WordSourceGender'], occKey: null, colClass: 'col-gender', aliases: ['WordSourceGender', 'gender'] }
    };

    function saveHistMatchesAlias(low, cfgVal, defVal, alias1, alias2) {
        var cfgLow = String(cfgVal || defVal).trim().toLowerCase();
        return low === cfgLow || low === alias1 || low === alias2;
    }

    function saveHistResolveDynamicColMeta(low, cfg) {
        if (saveHistMatchesAlias(low, cfg.trans, 'WordDestination', 'worddestination', 'word_translation')) {
            return { wordKey: 'translation', appKeys: ['trans', 'WordDestination', 'word_translation'], occKey: 'trans', colClass: 'col-translation', aliases: [cfg.trans || 'WordDestination', 'WordDestination', 'word_translation'] };
        }
        if (saveHistMatchesAlias(low, cfg.lemma, 'WordSource', 'wordsource', 'lemma')) {
            return { wordKey: 'lemma', appKeys: ['lemma', 'WordSource'], occKey: null, colClass: 'col-lemma', aliases: [cfg.lemma || 'WordSource', 'WordSource', 'lemma'] };
        }
        if (saveHistMatchesAlias(low, cfg.inflected, 'WordSourceInflectedForm', 'wordsourceinflectedform', 'inflected')) {
            return { wordKey: 'inflected', appKeys: ['inflected', 'WordSourceInflectedForm'], occKey: 'form', colClass: 'col-inflected', aliases: [cfg.inflected || 'WordSourceInflectedForm', 'WordSourceInflectedForm', 'inflected'] };
        }
        return null;
    }

    function saveHistResolveCommittedColumnMeta(colName, colCfg) {
        var low = String(colName || '').trim().toLowerCase();
        if (!low || low === 'deskselected' || low === '_delete') return null;
        return saveHistResolveDynamicColMeta(low, colCfg || {}) || _SAVE_HIST_STATIC_COL_META[low] || null;
    }

    function saveHistClearWordPendingForField(word, wordKey) {
        if (!word) return;
        if (wordKey === 'translation') {
            word.is_pending = false;
            word.pending_provider = null;
        } else if (wordKey === 'ipa') {
            word.is_ipa_pending = false;
        } else if (wordKey === 'morphology') {
            word.is_morph_pending = false;
        }
    }

    function saveHistCollectOccValues(occObj, occKey) {
        var vals = [];
        if (!occObj || !occKey) return vals;
        var keys = Object.keys(occObj).sort(function (a, b) { return parseInt(a, 10) - parseInt(b, 10); });
        for (var i = 0; i < keys.length; i++) {
            var ov = occObj[keys[i]];
            var s = (ov && ov[occKey] !== undefined && ov[occKey] !== null) ? String(ov[occKey]).trim() : '';
            if (s && vals.indexOf(s) === -1) vals.push(s);
        }
        return vals;
    }

    function saveHistComputeMergedValueFromOccObj(occObj, meta) {
        if (!meta) return null;
        var vals = saveHistCollectOccValues(occObj, meta.occKey);
        return vals.length ? vals.join(meta.wordKey === 'morphology' ? '; ' : ', ') : null;
    }

    function saveHistReadAppRowVal(subRow, appKeys) {
        if (!subRow) return '';
        for (var i = 0; i < appKeys.length; i++) {
            var v = subRow[appKeys[i]];
            if (v !== undefined && String(v).trim() !== '') return String(v).trim();
        }
        return '';
    }

    function saveHistFindCardSubVal(cards, subId, wordKey) {
        if (!Array.isArray(cards)) return '';
        for (var c = 0; c < cards.length; c++) {
            if (Number(cards[c].sentence_idx) === 0 || !cards[c].words) continue;
            for (var w = 0; w < cards[c].words.length; w++) {
                if (String(cards[c].words[w].row_id) === subId && cards[c].words[w][wordKey]) {
                    return String(cards[c].words[w][wordKey]).trim();
                }
            }
        }
        return '';
    }

    function saveHistComputeMergedOverviewField(word, meta, cards, appRows) {
        var vals = saveHistCollectOccValues(word.occurrence_data, meta.occKey);
        if (vals.length === 0 && word.all_row_ids && word.all_row_ids.length > 0) {
            for (var a = 0; a < word.all_row_ids.length; a++) {
                var subId = String(word.all_row_ids[a]);
                var subVal = saveHistReadAppRowVal(appRows ? appRows[subId] : null, meta.appKeys) ||
                    saveHistFindCardSubVal(cards, subId, meta.wordKey);
                if (subVal && vals.indexOf(subVal) === -1) vals.push(subVal);
            }
        }
        return vals.length ? vals.join(meta.wordKey === 'morphology' ? '; ' : ', ') : null;
    }

    function saveHistWordLemmaOrTargetMatches(word, delta, normTargetLem) {
        if (!normTargetLem || !word.lemma || saveHistNormalizeLemma(word.lemma) === normTargetLem) return true;
        return Array.isArray(word.occurrence_targets) && word.occurrence_targets.some(function (t) {
            return t && t.target_lemma && saveHistNormalizeLemma(t.target_lemma) === normTargetLem &&
                saveHistRowMatchesCoord(t, delta);
        });
    }

    function saveHistWordMatchesDeltaSentence(word, delta, normTargetLem) {
        var dWid = saveHistParsePositiveInt(delta && delta.word_id);
        var wWid = dWid !== null ? saveHistParsePositiveInt(word && word.word_id) : null;
        if (dWid !== null && wWid !== null && dWid !== wWid) return false;
        var hasCoord = Number(delta.sentence_idx) > 0 && delta.token_order !== '' && delta.token_order !== undefined && delta.token_order !== null;
        if (hasCoord && Number(word.sentence_idx) > 0) {
            if (!saveHistRowMatchesCoord(word, delta)) return false;
            return saveHistWordLemmaOrTargetMatches(word, delta, normTargetLem) || String(word.row_id) === String(delta.row_id);
        }
        return String(word.row_id) === String(delta.row_id);
    }

    function saveHistHasRowIdOverlap(allRowIds, matchedRowIds) {
        if (!Array.isArray(allRowIds) || !matchedRowIds.length) return false;
        var strIds = allRowIds.map(String);
        for (var i = 0; i < matchedRowIds.length; i++) {
            if (strIds.indexOf(matchedRowIds[i]) !== -1) return true;
        }
        return false;
    }

    function saveHistHasTargetCoordMatch(targets, delta) {
        if (!Array.isArray(targets) || !(Number(delta.sentence_idx) > 0)) return false;
        for (var i = 0; i < targets.length; i++) {
            if (targets[i] && saveHistRowMatchesCoord(targets[i], delta)) return true;
        }
        return false;
    }

    function saveHistOverviewWordMatchesDelta(word, matchedRowIds, delta, normTargetLem) {
        if (!saveHistWordLemmaOrTargetMatches(word, delta, normTargetLem)) return false;
        if (String(word.row_id) === String(delta.row_id)) return true;
        if (saveHistHasRowIdOverlap(word.all_row_ids, matchedRowIds)) return true;
        return delta.token_order !== '' && delta.token_order !== undefined && delta.token_order !== null &&
            saveHistHasTargetCoordMatch(word.occurrence_targets, delta);
    }

    function saveHistSyncOccurrenceTargetLemmaList(targets, delta, normTargetLem, newLemmaVal) {
        if (!Array.isArray(targets) || !newLemmaVal) return false;
        var changed = false;
        for (var i = 0; i < targets.length; i++) {
            var tgt = targets[i];
            if (!tgt || !saveHistRowMatchesCoord(tgt, delta) || !tgt.target_lemma) continue;
            if (normTargetLem && saveHistNormalizeLemma(tgt.target_lemma) !== normTargetLem) continue;
            tgt.target_lemma = newLemmaVal;
            changed = true;
        }
        return changed;
    }

    function saveHistCollectAppRowIds(appRows, matchedSentenceRowIds, delta) {
        var ids = matchedSentenceRowIds.slice();
        var rIdStr = (delta.row_id != null && String(delta.row_id) !== '') ? String(delta.row_id) : null;
        if (!rIdStr) return ids;
        if (ids.length === 0) {
            ids.push(rIdStr);
        } else if (ids.indexOf(rIdStr) === -1 && appRows[rIdStr]) {
            var existing = appRows[rIdStr];
            if (!(Number(delta.sentence_idx) > 0) || !Number(existing.sentence_idx) || saveHistRowMatchesCoord(existing, delta)) {
                ids.push(rIdStr);
            }
        }
        return ids;
    }

    function saveHistSeedLemma(knownLemma, delta) {
        if (knownLemma != null && String(knownLemma).trim() !== '') return String(knownLemma).trim();
        return delta.target_lemma ? String(delta.target_lemma).trim() : '';
    }

    function saveHistSyncCommittedDeltaToAppRows(appRows, matchedSentenceRowIds, delta, meta, val, knownLemma) {
        if (!appRows) return;
        var idsToUpdate = saveHistCollectAppRowIds(appRows, matchedSentenceRowIds, delta);
        var seedLem = saveHistSeedLemma(knownLemma, delta);
        for (var i = 0; i < idsToUpdate.length; i++) {
            var id = idsToUpdate[i];
            if (!appRows[id]) appRows[id] = { row_id: id, sentence_idx: delta.sentence_idx, token_order: delta.token_order };
            if (seedLem && !appRows[id].lemma) appRows[id].lemma = seedLem;
            for (var k = 0; k < meta.appKeys.length; k++) appRows[id][meta.appKeys[k]] = val;
        }
    }

    window.SaveHistory = {
        trimLemmaDisplay: saveHistTrimLemmaDisplay,
        normalizeLemma: saveHistNormalizeLemma,
        parsePositiveInt: saveHistParsePositiveInt,
        isLemmaColumn: saveHistIsLemmaColumn,
        validateLemmaValue: saveHistValidateLemmaValue,
        validateOutgoingBatch: saveHistValidateOutgoingBatch,
        deltaIdentity: saveHistDeltaKey,
        occIdentity: saveHistOccIdentity,
        actionItems: saveHistActionItems,
        recordIntent: saveHistRecordIntent,
        pendingDeltas: saveHistPendingDeltas,
        applySaveAcknowledgement: saveHistApplyAcknowledgement,
        applySaveRejection: saveHistApplyRejection,
        identifyRejectedDeltas: saveHistIdentifyRejectedDeltas,
        isStaleOrConflictRejection: saveHistIsStaleOrConflictRejection,
        formatConflictFeedback: saveHistFormatConflictFeedback,
        enrichWireDeltas: saveHistEnrichWireDeltas,
        classifyOrdinaryRecovery: saveHistClassifyOrdinaryRecovery,
        resolveCommittedColumnMeta: saveHistResolveCommittedColumnMeta,
        clearWordPendingForField: saveHistClearWordPendingForField,
        computeMergedValueFromOccObj: saveHistComputeMergedValueFromOccObj,
        computeMergedOverviewField: saveHistComputeMergedOverviewField,
        wordMatchesDeltaSentence: saveHistWordMatchesDeltaSentence,
        overviewWordMatchesDelta: saveHistOverviewWordMatchesDelta,
        syncOccurrenceTargetLemmaList: saveHistSyncOccurrenceTargetLemmaList,
        syncCommittedDeltaToAppRows: saveHistSyncCommittedDeltaToAppRows,
        hasPendingEdit: saveHistHasPendingEdit,
        planSaveBatch: saveHistPlanSaveBatch
    };
})();
