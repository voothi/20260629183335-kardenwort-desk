/** Update owns its read and observed recovery; effects are supplied by the host. */
(function () {
    'use strict';
    function coordinate(value, minimum) {
        return typeof value !== 'boolean' && value !== null && String(value).trim() !== '' &&
            Number.isInteger(Number(value)) && Number(value) >= minimum;
    }
    function payload(response) {
        return response.data && response.data.data ? response.data.data : response.data;
    }
    function hasProjection(data) {
        return typeof data.translatedText === 'string' || validRows(data.rows) || Array.isArray(data.sentences);
    }
    function validRows(rows) {
        return rows !== null && typeof rows === 'object' && !Array.isArray(rows);
    }
    function wrongOrigin(data, session) {
        return data.session_zid !== undefined && data.session_zid !== session;
    }
    function rejected(response, data) {
        return !response.ok || !data || data.status === 'error' || data.error_code;
    }
    function view(response, session) {
        var data = payload(response);
        if (rejected(response, data)) throw response;
        if (wrongOrigin(data, session)) throw new Error('Status origin mismatch');
        if (!hasProjection(data) && ['finished', 'translating'].indexOf(data.stage) === -1) {
            throw new Error('Invalid session status');
        }
        return data;
    }
    function updateLemmaText(item) {
        var raw = item && item.target_lemma !== undefined && item.target_lemma !== null ? item.target_lemma : '';
        return String(raw).trim().toLowerCase();
    }
    function updateLemmaKey(item) {
        return Number(item.sentence_idx) + ':' + Number(item.token_order) + ':' + updateLemmaText(item);
    }
    function actionableTextIndices(text) {
        var buckets = text.buckets;
        if (!buckets || typeof buckets !== 'object') return text.sentence_indices.map(Number);
        var out = [];
        ['failed', 'missing'].forEach(function(key) {
            if (Array.isArray(buckets[key])) out = out.concat(buckets[key].map(Number));
        });
        return out.length ? out : text.sentence_indices.map(Number);
    }
    function textTarget(text) {
        if (['missing', 'failed'].indexOf(text.state) === -1) return false;
        if (!Array.isArray(text.sentence_indices) || !text.sentence_indices.length) {
            throw new Error('Missing recovery sentence identity');
        }
        if (!text.sentence_indices.every(function(index) { return coordinate(index, 1); })) {
            throw new Error('Invalid recovery sentence identity');
        }
        return true;
    }
    function observedWorkState(work) {
        var hasPending = work.text.state === 'pending' || work.lemmas.some(function(i) { return i.state === 'pending'; });
        if (hasPending) return 'pending';
        var hasUnknown = work.text.state === 'unknown' ||
            !!(work.text.buckets && Array.isArray(work.text.buckets.unknown) && work.text.buckets.unknown.length) ||
            work.lemmas.some(function(i) { return i.state === 'unknown'; });
        return hasUnknown ? 'unknown' : 'complete';
    }
    function targets(work) {
        if (!work) return {text: false, lemmas: []};
        if (!work.text || !Array.isArray(work.lemmas)) throw new Error('Invalid unresolved work evidence');
        var lemmas = work.lemmas.filter(function(item) { return ['missing', 'failed'].indexOf(item.state) !== -1; });
        lemmas.forEach(function(item) {
            if (!coordinate(item.sentence_idx, 1) || !coordinate(item.token_order, 0)) {
                throw new Error('Missing recovery occurrence identity');
            }
        });
        return {text: textTarget(work.text), lemmas: lemmas};
    }
    function recoveryPlan(work) {
        var resolved = targets(work);
        if (!work) return {text: false, textIndices: [], lemmas: [], observed: 'complete'};
        return {
            text: resolved.text,
            textIndices: resolved.text ? actionableTextIndices(work.text) : [],
            lemmas: resolved.lemmas,
            observed: observedWorkState(work)
        };
    }
    function transition(state, phase, message) {
        var allowed = {saving: ['reading', 'failed'], reading: ['recovering', 'succeeded', 'failed', 'unknown'],
            recovering: ['succeeded', 'failed', 'unknown'], failed: ['saving'],
            unknown: [], succeeded: ['saving']};
        if ((allowed[state.phase] || []).indexOf(phase) === -1) throw new Error('Invalid Update transition');
        return {phase: phase, message: message || ''};
    }
    function busy(state) {
        return ['saving', 'reading', 'recovering'].indexOf(state.phase) !== -1;
    }
    function rejectedOutcomeStatus(error) {
        if (error && error.unknown === true) return 'unknown';
        if (error && error.committed === true) return 'saved_view_failed';
        return 'failed';
    }
    function fulfilledOutcomeStatus(value) {
        var raw = value && typeof value === 'object' ? (value.status || value.phase) : '';
        if (raw === 'uncertain') return 'unknown';
        if (['succeeded', 'skipped', 'refused', 'failed', 'unknown', 'saved_view_failed'].indexOf(raw) !== -1) {
            return raw;
        }
        return 'unknown';
    }
    function normalizeCommandOutcome(kind, settled, formatError) {
        if (settled.status === 'rejected') {
            return {kind: kind, status: rejectedOutcomeStatus(settled.reason), message: formatError(settled.reason)};
        }
        var status = fulfilledOutcomeStatus(settled.value);
        var msg = settled.value && typeof settled.value.message === 'string' ? settled.value.message : '';
        if (!msg && status === 'unknown') msg = kind + ' outcome was not acknowledged';
        return {kind: kind, status: status, message: msg};
    }
    function lemmaMatchesRequested(reqItem, afterItem) {
        if (Number(reqItem.sentence_idx) !== Number(afterItem.sentence_idx)) return false;
        if (Number(reqItem.token_order) !== Number(afterItem.token_order)) return false;
        var reqLem = updateLemmaText(reqItem);
        var afterLem = updateLemmaText(afterItem);
        return !reqLem || !afterLem || reqLem === afterLem;
    }
    function unresolvedTextRemains(requested, afterWork) {
        if (!requested.textIndices.length) return false;
        var state = afterWork.text.state;
        if (state === 'complete') return false;
        if (state === 'unknown' || state === 'pending') return true;
        var still = (afterWork.text.sentence_indices || []).map(Number);
        return requested.textIndices.some(function(idx) { return still.indexOf(idx) !== -1; });
    }
    function unresolvedLemmasRemain(requested, afterWork) {
        return requested.lemmas.some(function(reqItem) {
            return afterWork.lemmas.some(function(afterItem) {
                return afterItem.state !== 'complete' && lemmaMatchesRequested(reqItem, afterItem);
            });
        });
    }
    function checkCommittedResolution(requested, afterPayload) {
        if (!afterPayload || !afterPayload.unresolved_work) {
            return {valid: false, unresolved: true, reason: 'Committed verification evidence is unavailable'};
        }
        var afterWork = afterPayload.unresolved_work;
        if (!afterWork.text || !Array.isArray(afterWork.lemmas)) {
            return {valid: false, unresolved: true, reason: 'Malformed committed verification evidence'};
        }
        var unresolved = unresolvedTextRemains(requested, afterWork) || unresolvedLemmasRemain(requested, afterWork);
        return {valid: true, unresolved: unresolved, reason: unresolved ? 'unresolved work remains' : ''};
    }
    function outcomeLabel(outcome) {
        var prefix = outcome.kind === 'text' ? 'Text' : 'Words';
        if (outcome.status === 'succeeded') return prefix + ' saved';
        if (outcome.status === 'skipped') return 'recovery skipped: ' + (outcome.message || prefix + ' skipped');
        if (outcome.status === 'refused') return 'recovery refused: ' + (outcome.message || prefix + ' refused');
        if (outcome.status === 'unknown') return 'outcome unknown: ' + (outcome.message || prefix + ' uncertain');
        return 'recovery failed: ' + (outcome.message || prefix + ' failed');
    }
    function composeRecoveryMessage(outcomes, resolution) {
        var parts = outcomes.map(outcomeLabel);
        if (resolution && resolution.reason) parts.push(resolution.reason);
        return 'View refreshed; ' + parts.join('; ');
    }
    function isReadbackUnknown(error) {
        return !!(error && (error.unknown === true || error.message === 'Session status request timed out'));
    }
    function evaluateRecoverySettlement(outcomes, requested, readOutcome) {
        var hasUnknownCmd = outcomes.some(function(o) { return o.status === 'unknown'; });
        if (readOutcome.error) {
            var unk = hasUnknownCmd || isReadbackUnknown(readOutcome.error);
            var base = unk ? 'Update outcome unknown; server work may still be active: ' : 'View refreshed; recovery failed: ';
            return {phase: unk ? 'unknown' : 'failed', message: base + readOutcome.errorText, toastKind: 'error'};
        }
        var resolution = checkCommittedResolution(requested, readOutcome.payload);
        if (hasUnknownCmd || !resolution.valid) {
            return {
                phase: 'unknown',
                message: 'Update outcome unknown; ' + composeRecoveryMessage(outcomes, resolution),
                toastKind: 'error'
            };
        }
        var allSucceeded = outcomes.every(function(o) { return o.status === 'succeeded'; });
        if (allSucceeded && !resolution.unresolved) {
            return {phase: 'succeeded', message: 'Session updated', toastKind: 'success'};
        }
        return {phase: 'failed', message: composeRecoveryMessage(outcomes, resolution), toastKind: 'error'};
    }
    function noMutationOutcome(work) {
        if (work.observed === 'pending') {
            return {phase: 'succeeded', message: 'View refreshed; server work is still pending.', toastKind: 'info'};
        }
        if (work.observed === 'unknown') {
            return {phase: 'succeeded', message: 'View refreshed; translation status is unknown.', toastKind: 'info'};
        }
        return {phase: 'succeeded', message: 'Session updated', toastKind: 'success'};
    }
    function create(options) {
        var request = null, sequence = 0;
        function active(item) { return request === item && options.current(item.origin); }
        function publish(item, phase, message) {
            item.state = transition(item.state, phase, message);
            if (active(item)) options.project(item.state);
        }
        function read(item, readOpts) {
            return options.read(item.origin, readOpts || {committed: true, fresh: true}).then(function(response) {
                if (!active(item)) throw new Error('Inactive Update origin');
                var data = view(response, item.origin.session);
                options.apply(data);
                return data;
            });
        }
        function dispatchCommands(item, work) {
            var specs = [];
            if (work.text) specs.push({kind: 'text', run: function() { return options.text(item.origin); }});
            if (work.lemmas.length) specs.push({kind: 'words', run: function() { return options.words(item.origin, work.lemmas); }});
            return Promise.allSettled(specs.map(function(spec) { return Promise.resolve().then(spec.run); }))
                .then(function(results) {
                    return results.map(function(res, idx) {
                        return normalizeCommandOutcome(specs[idx].kind, res, options.error);
                    });
                });
        }
        function readCommittedAfter(item) {
            return read(item, {committed: true, fresh: true}).then(function(data) {
                return {payload: data, error: null, errorText: ''};
            }, function(err) {
                return {payload: null, error: err, errorText: options.error(err)};
            });
        }
        function recover(item, initialPayload) {
            var work = recoveryPlan(initialPayload.unresolved_work);
            if (!work.text && !work.lemmas.length) return Promise.resolve(noMutationOutcome(work));
            publish(item, 'recovering', 'View refreshed; recovery pending.');
            return dispatchCommands(item, work).then(function(outcomes) {
                if (!active(item)) throw new Error('Inactive Update origin');
                return readCommittedAfter(item).then(function(readOutcome) {
                    return evaluateRecoverySettlement(outcomes, work, readOutcome);
                });
            });
        }
        function failure(item, error) {
            if (!active(item)) return;
            var phase = 'failed';
            var prefix;
            if (item.state.phase === 'saving') {
                prefix = 'Update stopped because Save failed: ';
            } else if (isReadbackUnknown(error)) {
                phase = 'unknown';
                prefix = 'Update outcome unknown; server work may still be active: ';
            } else {
                prefix = item.state.phase === 'recovering' ? 'View refreshed; recovery failed: ' : 'Update failed: ';
            }
            publish(item, phase, prefix + options.error(error));
            options.notify(item.state.message, 'error');
        }
        function locked() {
            return request && active(request) && (busy(request.state) || request.state.phase === 'unknown');
        }
        function submit() {
            if (locked()) return request.promise;
            var item = {origin: options.origin(), id: ++sequence, state: {phase: 'saving', message: 'Updating...'}};
            request = item;
            options.project(item.state);
            item.promise = Promise.resolve().then(options.save).then(function() {
                if (!active(item)) throw new Error('Inactive Update origin');
                publish(item, 'reading', 'Reading committed view...');
                return read(item, {committed: true, fresh: true});
            }).then(function(initialPayload) {
                return recover(item, initialPayload);
            }).then(function(outcome) {
                if (!active(item)) return;
                publish(item, outcome.phase, outcome.message);
                options.notify(outcome.message, outcome.toastKind);
            }).catch(function(error) { failure(item, error); });
            return item.promise;
        }
        function refresh() {
            var origin = options.origin();
            return Promise.resolve().then(options.save).then(function() {
                return options.read(origin, {committed: true, fresh: true});
            }).then(function(response) {
                if (!options.current(origin)) return;
                options.apply(view(response, origin.session));
                options.notify('View refreshed; recovery status is unchanged.', 'info');
            }).catch(function(error) { options.notify('View refresh failed: ' + options.error(error), 'error'); });
        }
        return {submit: submit, refresh: refresh, snapshot: function() { return request && request.state; }};
    }
    window.UpdateOperation = {create: create, busy: busy, view: view, targets: targets, transition: transition,
        evaluateRecoverySettlement: evaluateRecoverySettlement, updateLemmaKey: updateLemmaKey};
})();
