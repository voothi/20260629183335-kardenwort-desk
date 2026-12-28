/** Export acknowledgement and ownership. All I/O is supplied by the host. */
(function () {
    'use strict';
    function unwrap(value) {
        var data = value && value.data ? value.data : value;
        return data && data.data ? data.data : data;
    }
    function effects(payload) {
        var value = payload.details && payload.details.export_effects;
        if (!value || value.prepared !== true || typeof value.favorites_saved !== 'boolean') return null;
        return ['not_requested','failed','unknown'].indexOf(value.import_state) === -1 ? null : value;
    }
    function safeExportBaseName(raw) {
        if (typeof raw !== 'string' || !raw) return '';
        var parts = raw.split(/[\\/]/);
        return parts[parts.length - 1] || '';
    }
    function artifactLabel(value) {
        return value ? safeExportBaseName(value.published_artifact) : '';
    }
    function formatOneExportComponent(entry) {
        var item = entry || {};
        var lbl = safeExportBaseName(item.label) || String(item.role || 'artifact');
        var st = typeof item.state === 'string' ? item.state : 'unknown';
        return lbl + ': ' + st;
    }
    function formatExportComponentList(items) {
        if (!Array.isArray(items) || !items.length) return '';
        return items.map(formatOneExportComponent).join(', ');
    }
    function partialPairOutcome(value) {
        var summary = formatExportComponentList(value.components);
        if (!summary) return null;
        var opTag = typeof value.operation_id === 'string' && value.operation_id ? ' [' + value.operation_id + ']' : '';
        var hint = typeof value.reconciliation === 'string' && value.reconciliation
            ? value.reconciliation : 'Reconcile affected files before retrying; Anki import was not started.';
        return {phase:'partial',message:'Export incomplete' + opTag + ' (' + summary + '). ' + hint};
    }
    function partialSelectionText(selState) {
        var detail = selState === 'failed'
            ? 'source selection failed to commit and Anki import was not started.'
            : 'source selection outcome is unknown and Anki import was not started.';
        return detail + ' Review the exported file before resending.';
    }
    function savedArtifactPrefix(value) {
        var name = artifactLabel(value);
        var fileTag = name ? ' (' + name + ')' : '';
        return (value.favorites_saved ? 'Favorites saved' : 'Export file prepared') + fileTag + '; ';
    }
    function partialProofFailedText(value) {
        var hint = typeof value.reconciliation === 'string' && value.reconciliation
            ? value.reconciliation : 'Reconcile the exported file before retrying.';
        var selNote = value.source_selection_state === 'failed'
            ? 'ownership proof failed, source selection was rolled back, and Anki import was not started. '
            : 'ownership proof failed and Anki import was not started. ';
        return selNote + hint;
    }
    function partialNotRequestedText(value) {
        var hint = typeof value.reconciliation === 'string' && value.reconciliation
            ? value.reconciliation : 'Review the exported file before retrying.';
        return 'export did not complete cleanly and Anki import was not started. ' + hint;
    }
    function partial(value) {
        var pairRes = partialPairOutcome(value);
        if (pairRes) return pairRes;
        var saved = savedArtifactPrefix(value);
        if (value.proof_failed === true) return {phase:'partial',message:saved + partialProofFailedText(value)};
        if (value.source_selection_state === 'failed' || value.source_selection_state === 'unknown') {
            return {phase:'partial',message:saved + partialSelectionText(value.source_selection_state)};
        }
        if (value.import_state === 'not_requested') {
            return {phase:'partial',message:saved + partialNotRequestedText(value)};
        }
        var importText = value.import_state === 'failed' ? 'Anki import failed and may have partial effects.' : 'Anki import outcome unknown.';
        return {phase:'partial',message:saved + importText + ' Check Anki before resending; completion cannot be confirmed here.'};
    }
    function classify(response, origin) {
        var payload = unwrap(response) || {};
        if (payload.session_zid !== undefined && payload.session_zid !== origin.session) return {phase:'unknown'};
        if (effects(payload)) return partial(effects(payload));
        if (response.nonJson) return {phase:'unknown'};
        if (rejected(response,payload)) return {phase:'failed',payload:payload};
        return acknowledged(payload);
    }
    function rejected(response,payload) { return !response.ok || payload.status === 'error' || payload.ok === false; }
    function feedbackKind(phase) {
        if (phase === 'succeeded') return 'success';
        return phase === 'failed' ? 'error' : 'warning';
    }
    function relocationNote(payload) {
        if (payload.destination_mode !== 'owner_contained' || payload.destination_relocated !== true) return '';
        return ' (saved in separate owner folder to preserve existing file)';
    }
    function acknowledgedSuffix(payload) {
        var skip = payload.source_selection_skipped === true ? ' (source selection skipped)' : '';
        return skip + relocationNote(payload);
    }
    function acknowledged(payload) {
        if (payload.status === 'skipped' && typeof payload.message === 'string') return {phase:'skipped',payload:payload};
        var outcomes = {ready:'prepared for export',favorites_saved:'saved to favorites',
            import_started:'queued for Anki import',import_complete:'exported to Anki'};
        var count = payload.exported_count;
        if (!Object.prototype.hasOwnProperty.call(outcomes,payload.delivery_state)) return {phase:'unknown'};
        if (!Number.isInteger(count) || count < 1) return {phase:'unknown'};
        var msg = count + (count === 1 ? ' card ' : ' cards ') + outcomes[payload.delivery_state];
        return {phase:'succeeded',message:msg + acknowledgedSuffix(payload)};
    }
    function positiveWordId(value) {
        var num = Number(value);
        return Number.isInteger(num) && num >= 1 ? num : null;
    }
    function exportCoordKey(target) {
        var tok = target.token_order !== undefined && target.token_order !== null ? Number(target.token_order) : -1;
        return Number(target.sentence_idx || 0) + ':' + tok;
    }
    function targetOwnerKey(target) {
        if (!target || typeof target !== 'object') return '';
        var wid = positiveWordId(target.word_id);
        if (wid !== null) return 'w:' + wid + ':' + exportCoordKey(target);
        var lem = typeof target.target_lemma === 'string' ? target.target_lemma.trim().toLowerCase() : '';
        return 'c:' + exportCoordKey(target) + ':' + lem;
    }
    function sortedUniqueKeys(items, keyFn) {
        var seen = Object.create(null);
        var out = [];
        (items || []).forEach(function (item) {
            var key = keyFn(item);
            if (key && !seen[key]) { seen[key] = true; out.push(key); }
        });
        return out.sort().join('|');
    }
    function hasWordIds(targets) {
        return Array.isArray(targets) && targets.length > 0 && targets.every(function (target) {
            return target && positiveWordId(target.word_id) !== null;
        });
    }
    function membershipSignature(payload) {
        if (!payload || typeof payload !== 'object') return '';
        var scope = payload.overview === true ? 'ov:' : 'sc:';
        var targets = payload.target_coordinates;
        if (hasWordIds(targets)) return scope + sortedUniqueKeys(targets, targetOwnerKey);
        var rows = sortedUniqueKeys(payload.selected_row_ids || payload.row_ids, function (id) { return String(Number(id)); });
        var coords = sortedUniqueKeys(targets, exportCoordKey);
        return scope + 'r:' + rows + ';c:' + coords;
    }
    function sameMembership(before, after) {
        var sigA = typeof before === 'string' ? before : membershipSignature(before);
        var sigB = typeof after === 'string' ? after : membershipSignature(after);
        return Boolean(sigA) && sigA === sigB;
    }
    function staleReviewSuffix(payload) {
        var code = payload && payload.error_code ? String(payload.error_code) : '';
        return code === 'ROW_STALE' ? ' Review the selection and start a fresh export.' : '';
    }
    function busy(state) { return ['saving','pending'].indexOf(state.phase) !== -1; }
    function risky(state) { return ['unknown','partial'].indexOf(state.phase) !== -1; }
    function transition(state, phase, message) {
        var allowed = {saving:['pending','failed','skipped'],pending:['succeeded','skipped','failed','unknown','partial']};
        if ((allowed[state.phase] || []).indexOf(phase) === -1) throw new Error('Invalid export transition');
        return {phase:phase,message:message || ''};
    }
    function create(options) {
        var request = null, sequence = 0;
        function active(item) { return request === item && options.current(item.origin); }
        function publish(item,phase,message) {
            item.state = transition(item.state,phase,message);
            if (active(item)) options.project(item);
        }
        function blocked() { return request && active(request) && (busy(request.state) || risky(request.state)); }
        function repeat() {
            if (request && active(request) && risky(request.state)) {
                options.project(request);
                options.notify(request.state.message,'warning');
            }
            return request && request.promise;
        }
        function finish(item,result) {
            var message = result.message || diagnostic(result);
            publish(item,result.phase,message);
            if (active(item)) options.notify(message,feedbackKind(result.phase));
            return item.state;
        }
        function diagnostic(result) {
            if (result.phase === 'unknown') return 'Export failed: result unknown; server or Anki work may still be active. Check Anki before resending; completion cannot be confirmed here.';
            if (result.phase === 'skipped') return 'Export skipped: ' + options.error(result.payload);
            return 'Export failed: ' + options.error(result.payload) + staleReviewSuffix(result.payload);
        }
        function send(item) {
            publish(item,'pending','Exporting...');
            return Promise.resolve().then(function() { return options.send(item); }).then(function(response) {
                if (active(item)) return finish(item,classify(response,item.origin));
            },function() {
                if (active(item)) return finish(item,{phase:'unknown'});
            });
        }
        function begin(command) {
            var item = {origin:command.origin,command:command,id:++sequence,state:{phase:'saving',message:'Saving before export...'}};
            request = item;
            options.project(item);
            item.promise = Promise.resolve().then(options.save).then(function() {
                if (active(item)) return prepare(item);
            },function(error) {
                if (active(item)) return finish(item,{phase:'failed',message:'Save failed; export stopped: ' + options.error(error)});
            });
            item.promise.catch(options.observe);
            return item.promise;
        }
        function prepare(item) {
            try {
                if (!item.command.payload) item.command.payload = options.prepare(item);
            } catch (error) {
                return finish(item,{phase:error.skipped ? 'skipped' : 'failed',
                    message:'Export stopped: ' + options.error(error)});
            }
            return send(item);
        }
        function submit(command) { return blocked() ? repeat() : begin(command); }
        function resend() {
            if (!request || !active(request) || !risky(request.state)) return Promise.resolve();
            return begin(request.command);
        }
        function dismiss() { if (request && active(request)) options.dismiss(); }
        return {submit:submit,blocked:blocked,repeat:repeat,resend:resend,dismiss:dismiss};
    }
    window.ExportOperation = {
        create:create,classify:classify,busy:busy,risky:risky,transition:transition,
        membershipSignature:membershipSignature,sameMembership:sameMembership
    };
})();
