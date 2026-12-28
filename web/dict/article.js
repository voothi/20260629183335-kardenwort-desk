/** Self-contained article-local interaction client for GoldenDict lookup articles. */
(function () {
    'use strict';

    function ensureAttr(el, name, value) {
        if (el && !el.getAttribute(name)) {
            el.setAttribute(name, value);
        }
    }

    function parseNonNegInt(raw) {
        var str = raw === null || raw === undefined ? '' : String(raw).trim();
        if (!/^\d+$/.test(str)) {
            return null;
        }
        return parseInt(str, 10);
    }

    function parsePosInt(raw) {
        var n = parseNonNegInt(raw);
        return n !== null && n >= 1 ? n : null;
    }

    function readAttr(checkbox, rowEl, name) {
        var val = checkbox.getAttribute(name);
        if (val !== null && val !== '') {
            return val;
        }
        return rowEl ? rowEl.getAttribute(name) : null;
    }

    function optionalLemma(entry) {
        if (typeof entry.target_lemma !== 'string') {
            return '';
        }
        return entry.target_lemma.trim();
    }

    function parseSingleTarget(entry) {
        if (!entry || typeof entry !== 'object') {
            return null;
        }
        var sIdx = parsePosInt(entry.sentence_idx);
        var tOrd = parseNonNegInt(entry.token_order);
        if (sIdx === null || tOrd === null) {
            return null;
        }
        var out = { sentence_idx: sIdx, token_order: tOrd };
        var lemma = optionalLemma(entry);
        if (lemma) {
            out.target_lemma = lemma;
        }
        return out;
    }

    function validateTargetArray(parsed) {
        var list = [];
        for (var i = 0; i < parsed.length; i++) {
            var target = parseSingleTarget(parsed[i]);
            if (!target) {
                return { ok: false, error: 'Invalid occurrence target coordinate' };
            }
            list.push(target);
        }
        return { ok: true, targets: list };
    }

    function parseOccurrenceTargets(checkbox, rowEl) {
        var raw = readAttr(checkbox, rowEl, 'data-occurrence-targets');
        if (!raw || raw.trim() === '') {
            return { ok: true, targets: [] };
        }
        var parsed;
        try {
            parsed = JSON.parse(raw);
        } catch (err) {
            console.error('[kardenwort-dict] Malformed data-occurrence-targets JSON:', err);
            return { ok: false, error: 'Malformed occurrence targets' };
        }
        if (!Array.isArray(parsed)) {
            return { ok: false, error: 'Malformed occurrence targets' };
        }
        return validateTargetArray(parsed);
    }

    function applyTargetDefaults(payload, occTargets) {
        if (occTargets.length === 0) {
            return;
        }
        if (payload.token_order === undefined) {
            payload.token_order = occTargets[0].token_order;
        }
        if (payload.sentence_idx === undefined) {
            payload.sentence_idx = occTargets[0].sentence_idx;
        }
        payload.occurrence_targets = occTargets;
    }

    function buildTagPayload(state, checkbox, rowEl, newStatus) {
        var rowId = parseNonNegInt(readAttr(checkbox, rowEl, 'data-row-id'));
        if (rowId === null) {
            return { error: 'Invalid row coordinate' };
        }
        var occ = parseOccurrenceTargets(checkbox, rowEl);
        if (!occ.ok) {
            return { error: occ.error };
        }
        var payload = {
            session_zid: state.sessionZid,
            language: state.language,
            row_id: rowId,
            status: Boolean(newStatus),
            fingerprint: state.fingerprint
        };
        var tokenOrder = parseNonNegInt(readAttr(checkbox, rowEl, 'data-token-order'));
        if (tokenOrder !== null) {
            payload.token_order = tokenOrder;
        }
        var sentenceIdx = parsePosInt(readAttr(checkbox, rowEl, 'data-sentence-idx'));
        if (sentenceIdx !== null) {
            payload.sentence_idx = sentenceIdx;
        }
        applyTargetDefaults(payload, occ.targets);
        return { payload: payload };
    }

    function setRowSelected(rowEl, selected) {
        if (!rowEl) {
            return;
        }
        if (selected) {
            rowEl.classList.add('kw-row-selected');
        } else {
            rowEl.classList.remove('kw-row-selected');
        }
        rowEl.setAttribute('data-selected', selected ? '1' : '0');
    }

    function clearStatusTimer(state) {
        if (state.statusTimer) {
            clearTimeout(state.statusTimer);
            state.statusTimer = null;
        }
    }

    function scheduleStatusClear(root, state, autoClearMs) {
        if (!autoClearMs) {
            return;
        }
        state.statusTimer = setTimeout(function () {
            setStatus(root, state, '', '', 0);
        }, autoClearMs);
    }

    function setStatus(root, state, msg, kind, autoClearMs) {
        var statusEl = root.querySelector('.kw-interactive-status');
        if (!statusEl) {
            return;
        }
        ensureAttr(statusEl, 'data-testid', 'kw-dict-status');
        ensureAttr(statusEl, 'role', 'status');
        clearStatusTimer(state);
        statusEl.textContent = msg || '';
        statusEl.classList.remove('is-visible', 'is-success', 'is-error', 'is-pending');
        if (msg) {
            statusEl.classList.add('is-visible', 'is-' + (kind || 'success'));
            scheduleStatusClear(root, state, autoClearMs);
        }
    }

    function unwrapPayload(payload) {
        if (!payload || typeof payload !== 'object') {
            return {};
        }
        if (payload.data && typeof payload.data === 'object') {
            return payload.data;
        }
        return payload;
    }

    function parseJsonObject(txt) {
        try {
            var parsed = JSON.parse(txt);
            return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
                ? parsed : { _nonJson: true, rawText: txt };
        } catch (err) {
            console.error('[kardenwort-dict] Non-JSON server response:', err);
            return { _nonJson: true, rawText: txt };
        }
    }

    function readJsonResponse(res) {
        return res.text().then(function (txt) {
            if (!txt || !String(txt).trim()) {
                return { _nonJson: true, _emptyBody: true, rawText: txt || '' };
            }
            return parseJsonObject(txt);
        });
    }

    function extractErrorCode(payload, inner) {
        if (payload && payload.error_code) {
            return String(payload.error_code);
        }
        if (inner && inner.error_code) {
            return String(inner.error_code);
        }
        return '';
    }

    function readStringMessage(obj) {
        if (obj && typeof obj.message === 'string') {
            return obj.message;
        }
        return '';
    }

    function extractErrorMessage(payload, inner) {
        return readStringMessage(payload) || readStringMessage(inner);
    }

    function formatConflictMessage(code, msg) {
        if (code === 'ROW_STALE') {
            return 'Stale data (409 ROW_STALE) - refresh article';
        }
        if (code === 'ROW_BUSY') {
            return 'Busy (409 ROW_BUSY) - try again';
        }
        return 'Conflict (409): ' + (msg || 'ROW_STALE');
    }

    function formatErrorResponse(res, payload, fallbackLabel) {
        var inner = unwrapPayload(payload);
        var code = extractErrorCode(payload, inner);
        var msg = extractErrorMessage(payload, inner);
        if (payload && payload._nonJson) {
            return fallbackLabel + ' (HTTP ' + res.status + ')';
        }
        if (res.status === 403) {
            return 'Unauthorized (403)';
        }
        if (res.status === 409) {
            return formatConflictMessage(code, msg);
        }
        return msg || (fallbackLabel + ' (HTTP ' + res.status + ')');
    }

    function isFailureResponse(res, payload) {
        var inner = unwrapPayload(payload);
        if (!res.ok) {
            return true;
        }
        if (payload && (payload._nonJson || payload.status === 'error')) {
            return true;
        }
        return inner.ok === false;
    }

    function revertCheckboxIfCurrent(checkbox, rowEl, seq) {
        if (checkbox._kwTagSeq !== seq) {
            return;
        }
        var ack = Boolean(checkbox._kwAckChecked);
        checkbox.checked = ack;
        setRowSelected(rowEl, ack);
    }

    function recordFailedCheckbox(state, checkbox) {
        if (state.failedBoxes.indexOf(checkbox) === -1) {
            state.failedBoxes.push(checkbox);
        }
    }

    function clearRetriedCheckbox(state, checkbox) {
        var idx = state.failedBoxes.indexOf(checkbox);
        if (idx !== -1) {
            state.failedBoxes.splice(idx, 1);
        }
        if (state.failedBoxes.length === 0) {
            state.lastTagError = null;
        }
    }

    function canShowTagStatus(state) {
        return !state.lastTagError && !state.lastExportError && !state.exportInFlight;
    }

    function failTagMutation(root, state, checkbox, rowEl, seq, errorMsg) {
        state.lastTagError = errorMsg;
        state.lastExportError = null;
        recordFailedCheckbox(state, checkbox);
        revertCheckboxIfCurrent(checkbox, rowEl, seq);
        setStatus(root, state, errorMsg, 'error', 0);
    }

    function hasMatchingSession(state, payload, inner) {
        var zid = inner && inner.session_zid !== undefined ? inner.session_zid : (payload && payload.session_zid);
        return typeof zid === 'string' && zid === state.sessionZid;
    }

    function isValidTagAck(state, payload, inner) {
        if (!payload || (payload.status !== 'success' && inner.status !== 'success')) {
            return false;
        }
        if (!hasMatchingSession(state, payload, inner)) {
            return false;
        }
        return typeof inner.fingerprint === 'string' && inner.fingerprint.trim().length > 0;
    }

    function applyTagSuccess(root, state, checkbox, newStatus, payload) {
        var inner = unwrapPayload(payload);
        state.fingerprint = inner.fingerprint.trim();
        checkbox._kwAckChecked = newStatus;
        clearRetriedCheckbox(state, checkbox);
        if (state.pendingTagCount <= 1 && canShowTagStatus(state)) {
            setStatus(root, state, 'Saved', 'success', 1500);
        }
    }

    function postJson(state, path, payload) {
        return fetch(state.serverUrl + path, {
            method: 'POST',
            referrerPolicy: 'strict-origin-when-cross-origin',
            headers: {
                'Content-Type': 'application/json',
                'X-API-Token': state.apiToken
            },
            body: JSON.stringify(payload)
        });
    }

    function handleTagResponse(root, state, checkbox, rowEl, newStatus, seq, res) {
        return readJsonResponse(res).then(function (payload) {
            if (isFailureResponse(res, payload)) {
                failTagMutation(root, state, checkbox, rowEl, seq, formatErrorResponse(res, payload, 'Error updating tag'));
                return;
            }
            var inner = unwrapPayload(payload);
            if (!isValidTagAck(state, payload, inner)) {
                failTagMutation(root, state, checkbox, rowEl, seq, 'Tag outcome unconfirmed: invalid server acknowledgement');
                return;
            }
            applyTagSuccess(root, state, checkbox, newStatus, payload);
        });
    }

    function decrementPending(state) {
        state.pendingTagCount = Math.max(0, state.pendingTagCount - 1);
    }

    function executeTagMutation(root, state, checkbox, rowEl, newStatus, seq) {
        var built = buildTagPayload(state, checkbox, rowEl, newStatus);
        if (built.error) {
            failTagMutation(root, state, checkbox, rowEl, seq, built.error);
            decrementPending(state);
            return Promise.resolve();
        }
        return postJson(state, '/api/v1/tag', built.payload)
            .then(function (res) {
                return handleTagResponse(root, state, checkbox, rowEl, newStatus, seq, res);
            })
            .catch(function (err) {
                console.error('[kardenwort-dict] Tag request failed:', err);
                failTagMutation(root, state, checkbox, rowEl, seq, 'Offline (tag failed)');
            })
            .then(function () {
                decrementPending(state);
            });
    }

    function beginTagBatchIfIdle(state) {
        if (state.pendingTagCount === 0) {
            state.lastTagError = null;
            state.failedBoxes = [];
            if (!state.exportInFlight) {
                state.lastExportError = null;
            }
        }
    }

    function bindCheckbox(root, state, checkbox) {
        ensureAttr(checkbox, 'data-testid', 'kw-dict-tag-checkbox');
        checkbox._kwAckChecked = Boolean(checkbox.checked);
        checkbox._kwTagSeq = 0;
        checkbox.addEventListener('change', function () {
            var newStatus = Boolean(checkbox.checked);
            var rowEl = closestRow(checkbox);
            setRowSelected(rowEl, newStatus);
            checkbox._kwTagSeq += 1;
            var seq = checkbox._kwTagSeq;
            beginTagBatchIfIdle(state);
            state.pendingTagCount += 1;
            if (canShowTagStatus(state)) {
                setStatus(root, state, 'Saving...', 'pending', 0);
            }
            state.tagQueue = state.tagQueue.then(function () {
                return executeTagMutation(root, state, checkbox, rowEl, newStatus, seq);
            });
        });
    }

    function targetDedupKey(target) {
        var keyLemma = typeof target.target_lemma === 'string' ? target.target_lemma.trim() : '';
        return target.sentence_idx + ':' + target.token_order + ':' + keyLemma;
    }

    function appendUniqueTarget(acc, sessionZid, target) {
        var item = {
            sentence_idx: target.sentence_idx,
            token_order: target.token_order,
            session_zid: sessionZid
        };
        var keyLemma = typeof target.target_lemma === 'string' ? target.target_lemma.trim() : '';
        if (keyLemma) {
            item.target_lemma = keyLemma;
        }
        var key = targetDedupKey(item);
        if (!acc.seen[key]) {
            acc.seen[key] = true;
            acc.targetCoordinates.push(item);
        }
    }

    function closestRow(checkbox) {
        return checkbox.closest ? checkbox.closest('tr') : null;
    }

    function appendOccurrenceList(acc, sessionZid, targets) {
        for (var i = 0; i < targets.length; i++) {
            appendUniqueTarget(acc, sessionZid, targets[i]);
        }
    }

    function collectCheckboxExportItem(cb, acc, sessionZid) {
        var rowEl = closestRow(cb);
        var occ = parseOccurrenceTargets(cb, rowEl);
        if (!occ.ok) {
            return occ.error;
        }
        var rowId = parseNonNegInt(readAttr(cb, rowEl, 'data-row-id'));
        var tokenOrder = parseNonNegInt(readAttr(cb, rowEl, 'data-token-order'));
        var sentenceIdx = parsePosInt(readAttr(cb, rowEl, 'data-sentence-idx'));
        if (rowId !== null) {
            acc.selectedRowIds.push(rowId);
        }
        if (tokenOrder !== null) {
            acc.tokenOrders.push(tokenOrder);
        }
        if (occ.targets.length > 0) {
            appendOccurrenceList(acc, sessionZid, occ.targets);
            return '';
        }
        if (sentenceIdx !== null && tokenOrder !== null) {
            appendUniqueTarget(acc, sessionZid, { sentence_idx: sentenceIdx, token_order: tokenOrder });
        }
        return '';
    }

    function collectExportTargets(root, sessionZid) {
        var boxes = root.querySelectorAll('.kw-tag-checkbox');
        var acc = { selectedRowIds: [], tokenOrders: [], targetCoordinates: [], seen: {} };
        for (var i = 0; i < boxes.length; i++) {
            if (!boxes[i]._kwAckChecked) {
                continue;
            }
            var err = collectCheckboxExportItem(boxes[i], acc, sessionZid);
            if (err) {
                return { error: err };
            }
        }
        return acc;
    }

    function buildExportPayload(state, collected) {
        var payload = {
            session_zid: state.sessionZid,
            language: state.language,
            selected_row_ids: collected.selectedRowIds,
            fingerprint: state.fingerprint
        };
        if (collected.targetCoordinates.length > 0) {
            payload.target_coordinates = collected.targetCoordinates;
        } else if (collected.tokenOrders.length > 0) {
            payload.token_orders = collected.tokenOrders;
        }
        return payload;
    }

    function finishExportButton(state, btn) {
        state.exportInFlight = false;
        if (btn) {
            btn.disabled = false;
        }
    }

    function failExport(root, state, msg) {
        state.lastExportError = msg;
        setStatus(root, state, msg, 'error', 0);
    }

    function safeArticleBaseName(raw) {
        if (typeof raw !== 'string' || !raw) {
            return '';
        }
        var parts = raw.split(/[\\/]/);
        return parts[parts.length - 1] || '';
    }

    function formatArticleComponentSummary(items) {
        if (!Array.isArray(items) || !items.length) {
            return '';
        }
        return items.map(function (entry) {
            var item = entry || {};
            var lbl = safeArticleBaseName(item.label) || String(item.role || 'artifact');
            var st = typeof item.state === 'string' ? item.state : 'unknown';
            return lbl + ': ' + st;
        }).join(', ');
    }

    function resolveArticleExportDetails(payload, inner) {
        var details = (payload && payload.details) || (inner && inner.details);
        return details && typeof details === 'object' ? details : null;
    }

    function extractArticleExportEffects(details) {
        return details.export_effects && typeof details.export_effects === 'object'
            ? details.export_effects : null;
    }

    function readArticleEffectField(fx, details, key) {
        return (fx && fx[key]) || details[key];
    }

    function formatArticleComponentOutcome(summary, opId, hint) {
        var opTag = typeof opId === 'string' && opId ? ' [' + opId + ']' : '';
        var tail = typeof hint === 'string' && hint ? ' ' + hint : ' Reconcile affected files before retrying.';
        return 'Export incomplete' + opTag + ' (' + summary + ').' + tail;
    }

    function formatArticlePreparedTag(fx) {
        var name = safeArticleBaseName(fx.published_artifact);
        return name ? ' (' + name + ')' : '';
    }

    function isArticleProofFailure(details, fx) {
        return fx.proof_failed === true || details.proof_failed === true;
    }

    function formatArticleProofFailed(tag, fx, hint) {
        var sel = fx.source_selection_state === 'failed' ? ', source selection was rolled back,' : '';
        var tail = typeof hint === 'string' && hint ? ' ' + hint : ' Reconcile the exported file before retrying.';
        return 'Export saved' + tag + '; ownership proof failed' + sel + ' and Anki import was not started.' + tail;
    }

    function formatArticleNotRequested(tag, hint) {
        var nrTail = typeof hint === 'string' && hint ? ' ' + hint : ' Review the exported file before retrying.';
        return 'Export saved' + tag + '; export did not complete cleanly and Anki import was not started.' + nrTail;
    }

    function formatArticlePreparedEffect(details, fx, hint) {
        var tag = formatArticlePreparedTag(fx);
        if (isArticleProofFailure(details, fx)) {
            return formatArticleProofFailed(tag, fx, hint);
        }
        if (fx.source_selection_state === 'failed' || fx.source_selection_state === 'unknown') {
            return 'Export saved' + tag + '; source selection did not complete and Anki import was not started.';
        }
        if (fx.import_state === 'not_requested') {
            return formatArticleNotRequested(tag, hint);
        }
        return 'Export saved' + tag + '; Anki import ' + (fx.import_state === 'failed' ? 'failed.' : 'outcome unknown.');
    }

    function formatArticleExportEffects(payload, inner) {
        var details = resolveArticleExportDetails(payload, inner);
        if (!details) {
            return '';
        }
        var fx = extractArticleExportEffects(details);
        var summary = formatArticleComponentSummary(readArticleEffectField(fx, details, 'components'));
        var hint = readArticleEffectField(fx, details, 'reconciliation');
        if (summary) {
            return formatArticleComponentOutcome(summary, readArticleEffectField(fx, details, 'operation_id'), hint);
        }
        return fx && fx.prepared === true ? formatArticlePreparedEffect(details, fx, hint) : '';
    }

    function isValidExportDelivery(deliveryState) {
        return ['ready', 'favorites_saved', 'import_started', 'import_complete'].indexOf(deliveryState) !== -1;
    }

    function isValidExportAck(state, payload, inner) {
        if (!payload || (payload.status !== 'success' && inner.status !== 'success')) {
            return false;
        }
        if (!hasMatchingSession(state, payload, inner)) {
            return false;
        }
        return isValidExportDelivery(inner.delivery_state) &&
            Number.isInteger(inner.exported_count) && inner.exported_count >= 1;
    }

    function isSkippedExport(state, payload, inner) {
        if (inner.status !== 'skipped' && (!payload || payload.status !== 'skipped')) {
            return false;
        }
        var zid = inner.session_zid !== undefined ? inner.session_zid : (payload && payload.session_zid);
        return zid === undefined || zid === state.sessionZid;
    }

    function formatExportSuccessMessage(inner) {
        var suffix = inner.exported_count === 1 ? ' card' : ' cards';
        var moved = (inner.destination_mode === 'owner_contained' && inner.destination_relocated === true)
            ? ' (separate owner folder)' : '';
        var skipNote = inner.source_selection_skipped === true ? ' (source selection skipped)' : '';
        return 'Exported ' + inner.exported_count + suffix + skipNote + moved;
    }

    function handleExportResponse(root, state, res) {
        return readJsonResponse(res).then(function (payload) {
            var inner = unwrapPayload(payload);
            if (isFailureResponse(res, payload)) {
                var fxMsg = formatArticleExportEffects(payload, inner);
                failExport(root, state, fxMsg || ('Export failed: ' + formatErrorResponse(res, payload, 'Export failed')));
                return;
            }
            if (isSkippedExport(state, payload, inner)) {
                state.lastExportError = null;
                setStatus(root, state, inner.message || payload.message || 'Export skipped', 'error', 2500);
                return;
            }
            if (!isValidExportAck(state, payload, inner)) {
                failExport(root, state, 'Export outcome unknown: invalid server acknowledgement; verify exported files before retrying.');
                return;
            }
            state.lastExportError = null;
            setStatus(root, state, formatExportSuccessMessage(inner), 'success', 2500);
        });
    }

    function checkboxSelectionKey(cb) {
        var rowEl = closestRow(cb);
        var rowId = readAttr(cb, rowEl, 'data-row-id') || '';
        var sent = readAttr(cb, rowEl, 'data-sentence-idx') || '';
        var tok = readAttr(cb, rowEl, 'data-token-order') || '';
        var occ = readAttr(cb, rowEl, 'data-occurrence-targets') || '';
        return rowId + ':' + sent + ':' + tok + ':' + occ;
    }

    function captureExportSelectionSignature(root, useAck) {
        var boxes = root.querySelectorAll('.kw-tag-checkbox');
        var keys = [];
        for (var i = 0; i < boxes.length; i++) {
            var active = useAck ? Boolean(boxes[i]._kwAckChecked) : Boolean(boxes[i].checked);
            if (active) {
                keys.push(checkboxSelectionKey(boxes[i]));
            }
        }
        return keys.sort().join('|');
    }

    function dispatchExport(root, state, btn) {
        var collected = collectExportTargets(root, state.sessionZid);
        if (collected.error) {
            failExport(root, state, collected.error);
            finishExportButton(state, btn);
            return Promise.resolve();
        }
        setStatus(root, state, 'Exporting...', 'pending', 0);
        return postJson(state, '/api/v1/export', buildExportPayload(state, collected))
            .then(function (res) {
                return handleExportResponse(root, state, res);
            })
            .catch(function (err) {
                console.error('[kardenwort-dict] Export request failed:', err);
                failExport(root, state, 'Export outcome uncertain: connection lost; effects may have been saved. Verify before retrying.');
            })
            .then(function () {
                finishExportButton(state, btn);
            });
    }

    function finishOrDispatchExport(root, state, btn, waitedForTags, intendedSig) {
        if (state.pendingTagCount > 0) {
            return drainTagQueueAndExport(root, state, btn, true, intendedSig);
        }
        if (waitedForTags && state.lastTagError) {
            failExport(root, state, 'Export cancelled: ' + state.lastTagError);
            finishExportButton(state, btn);
            return Promise.resolve();
        }
        if (captureExportSelectionSignature(root, false) !== intendedSig ||
            captureExportSelectionSignature(root, true) !== intendedSig) {
            failExport(root, state, 'Export stopped: selection changed before export; review selection and click Export again.');
            finishExportButton(state, btn);
            return Promise.resolve();
        }
        var exportPromise = dispatchExport(root, state, btn);
        state.tagQueue = state.tagQueue.then(function () {
            return exportPromise;
        });
        return exportPromise;
    }

    function drainTagQueueAndExport(root, state, btn, waitedForTags, intendedSig) {
        var tail = state.tagQueue;
        return tail.then(function () {
            return finishOrDispatchExport(root, state, btn, waitedForTags, intendedSig);
        });
    }

    function beginExportAttempt(root, state, btn) {
        state.exportInFlight = true;
        state.lastExportError = null;
        btn.disabled = true;
        var intendedSig = captureExportSelectionSignature(root, false);
        var waitedForTags = state.pendingTagCount > 0;
        beginTagBatchIfIdle(state);
        setStatus(root, state, waitedForTags ? 'Saving selection...' : 'Exporting...', 'pending', 0);
        drainTagQueueAndExport(root, state, btn, waitedForTags, intendedSig);
    }

    function bindExportButton(root, state) {
        var btn = root.querySelector('.kw-export-btn');
        if (!btn) {
            return;
        }
        ensureAttr(btn, 'data-testid', 'kw-dict-export-btn');
        btn.addEventListener('click', function () {
            if (state.exportInFlight) {
                return;
            }
            beginExportAttempt(root, state, btn);
        });
    }

    function readArticleConfig(root) {
        var el = root.querySelector('script.kw-article-config[type="application/json"]');
        if (!el) {
            console.error('[kardenwort-dict] Missing script.kw-article-config');
            return null;
        }
        try {
            var cfg = JSON.parse(el.textContent || '');
            if (!cfg || typeof cfg !== 'object') {
                console.error('[kardenwort-dict] Article config must be a JSON object');
                return null;
            }
            return cfg;
        } catch (err) {
            console.error('[kardenwort-dict] Malformed article config JSON:', err);
            return null;
        }
    }

    function safeRoleFields(cfg) {
        if (cfg.role_fields && typeof cfg.role_fields === 'object') {
            return cfg.role_fields;
        }
        return {};
    }

    function asConfigString(val) {
        return val === null || val === undefined ? '' : String(val);
    }

    function createArticleState(articleId, cfg) {
        return {
            articleId: articleId,
            serverUrl: asConfigString(cfg.server_url).replace(/\/+$/, ''),
            sessionZid: asConfigString(cfg.session_zid),
            apiToken: asConfigString(cfg.api_token),
            language: asConfigString(cfg.language),
            fingerprint: asConfigString(cfg.fingerprint),
            roleFields: safeRoleFields(cfg),
            tagQueue: Promise.resolve(),
            pendingTagCount: 0,
            lastTagError: null,
            failedBoxes: [],
            lastExportError: null,
            exportInFlight: false,
            statusTimer: null
        };
    }

    function isReadOnlyPreviewRoot(root) {
        return root.getAttribute('data-kw-read-only-preview') === '1';
    }

    function bindArticleControls(root, state) {
        var checkboxes = root.querySelectorAll('.kw-tag-checkbox');
        for (var i = 0; i < checkboxes.length; i++) {
            bindCheckbox(root, state, checkboxes[i]);
        }
        bindExportButton(root, state);
    }

    function bindArticleRoot(root) {
        if (root.getAttribute('data-kw-article-bound') === '1' || isReadOnlyPreviewRoot(root)) {
            return;
        }
        ensureAttr(root, 'data-testid', 'kw-dict-article');
        ensureAttr(root, 'role', 'article');
        var cfg = readArticleConfig(root);
        if (!cfg) {
            root.setAttribute('data-kw-article-bound', '1');
            setStatus(root, { statusTimer: null }, 'Invalid article config', 'error', 0);
            return;
        }
        if (cfg.read_only_preview === true) {
            return;
        }
        root.setAttribute('data-kw-article-bound', '1');
        bindArticleControls(root, createArticleState(root.getAttribute('data-kw-article-id') || '', cfg));
    }

    function initAllArticles() {
        var roots = document.querySelectorAll('.kw-lookup-container[data-kw-article-id]');
        for (var i = 0; i < roots.length; i++) {
            if (isReadOnlyPreviewRoot(roots[i])) {
                continue;
            }
            bindArticleRoot(roots[i]);
        }
    }

    initAllArticles();
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', initAllArticles);
    }
})();
