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
    function textTarget(text) {
        if (['missing', 'failed'].indexOf(text.state) === -1) return false;
        if (!Array.isArray(text.sentence_indices) || !text.sentence_indices.length) throw new Error('Missing recovery sentence identity');
        if (!text.sentence_indices.every(function(index) { return coordinate(index, 1); })) throw new Error('Invalid recovery sentence identity');
        return true;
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
    function create(options) {
        var request = null, sequence = 0;
        function active(item) { return request === item && options.current(item.origin); }
        function publish(item, phase, message) {
            item.state = transition(item.state, phase, message);
            if (active(item)) options.project(item.state);
        }
        function read(item) {
            return options.read(item.origin).then(function(response) {
                if (!active(item)) throw new Error('Inactive Update origin');
                var payload = view(response, item.origin.session);
                options.apply(payload);
                return payload;
            });
        }
        function recover(item, payload) {
            var work = targets(payload.unresolved_work), commands = [];
            if (work.text) commands.push(function() { return options.text(item.origin); });
            if (work.lemmas.length) commands.push(function() { return options.words(item.origin, work.lemmas); });
            if (!commands.length) return;
            publish(item, 'recovering', 'View refreshed; recovery pending.');
            return Promise.allSettled(commands.map(function(command) { return Promise.resolve().then(command); })).then(function(results) {
                var rejected = results.find(function(result) { return result.status === 'rejected'; });
                if (rejected) throw rejected.reason;
                return read(item);
            });
        }
        function failure(item, error) {
            if (!active(item)) return;
            if (item.state.phase === 'saving') {
                publish(item, 'failed', 'Update stopped because Save failed: ' + options.error(error));
                options.notify(item.state.message, 'error');
                return;
            }
            var uncertain = error && (error.unknown === true || error.message === 'Session status request timed out');
            var prefix = item.state.phase === 'recovering' ? 'View refreshed; recovery failed: ' : 'Update failed: ';
            if (uncertain) prefix = 'Update outcome unknown; server work may still be active: ';
            publish(item, uncertain ? 'unknown' : 'failed', prefix + options.error(error));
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
                return read(item);
            }).then(function(payload) { return recover(item, payload); }).then(function() {
                if (!active(item)) return;
                publish(item, 'succeeded', 'Session updated');
                options.notify('Session updated', 'success');
            }).catch(function(error) { failure(item, error); });
            return item.promise;
        }
        function refresh() {
            var origin = options.origin();
            return Promise.resolve().then(options.save).then(function() { return options.read(origin); }).then(function(response) {
                if (!options.current(origin)) return;
                options.apply(view(response, origin.session));
                options.notify('View refreshed; recovery status is unchanged.', 'info');
            }).catch(function(error) { options.notify('View refresh failed: ' + options.error(error), 'error'); });
        }
        return {submit: submit, refresh: refresh, snapshot: function() { return request && request.state; }};
    }
    window.UpdateOperation = {create: create, busy: busy, view: view, targets: targets, transition: transition};
})();
