/** Request-owned Re-word lifecycle; effects stay at the browser boundary. */
(function () {
    'use strict';
    function busy(state) {
        return state.phase === 'pending' || state.phase === 'applying';
    }
    function errorData(value) {
        var data = value && value.data ? value.data : value;
        return data && data.data ? data.data : data;
    }
    function safeText(text, secrets, limit) {
        text = String(text || 'Operation failed');
        if (/[<>]/.test(text)) return 'Operation failed';
        text = text.split(/\b(?:prompt(?:_body)?|source(?:_text)?|payload|request_body|raw_body|response_body|stack|traceback)\s*[:=]/i)[0];
        text = text.replace(/https?:\/\/\S+/gi, '[endpoint]');
        text = text.replace(/\bauthorization\s*[:=]\s*(?:bearer\s+|basic\s+)?\S+/gi, 'authorization=[redacted]');
        text = text.replace(/\b(api[-_ ]?key|api[-_]?token|password|token|secret)["']?\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s,;]+)/gi, '$1=[redacted]');
        secrets.forEach(function(secret) { if (secret) text = text.split(secret).join('[redacted]'); });
        return text.replace(/\s+/g, ' ').trim().slice(0, limit || 400) || 'Operation failed';
    }
    function errorText(data, fallback) {
        return typeof data === 'string' ? data : (data.message || data.error || fallback || 'Operation failed');
    }
    function error(value, secrets, fallback) {
        var data = errorData(value) || {};
        var text = errorText(data, fallback);
        var trace = data.trace_id;
        var suffix = / \[Trace: ([A-Za-z0-9_.:-]{1,96})\]$/.exec(text);
        if (suffix) {
            text = text.slice(0, suffix.index);
            trace = trace || suffix[1];
        }
        var message = safeText(text, secrets).replace(/^Re-word failed:\s*/i, '');
        if (typeof trace === 'string' && /^[A-Za-z0-9_.:-]{1,96}$/.test(trace) && safeText(trace, secrets) === trace) {
            message += ' [Trace: ' + trace + ']';
        }
        return message;
    }

    function response(value, session, manifest) {
        var payload = errorData(value);
        value.payload = payload;
        if (payload && payload.status === 'error') { value.ok = false; return value; }
        value.outcome = 'unknown';
        if (!value.ok || !payload || (payload.session_zid !== undefined && payload.session_zid !== session)) return value;
        if (payload.status === 'skipped' && typeof payload.message === 'string') {
            value.outcome = 'skipped'; return value;
        }
        return committedResponse(value, payload, manifest || {});
    }
    function committedResponse(value, payload, manifest) {
        var success = payload.status === 'success' || (payload.ok === true && !payload.status);
        var rows = resolvedRows(payload.rows, manifest);
        if (success && committedRows(rows)) {
            value.payload = Object.assign({}, payload, {rows: rows});
            value.outcome = 'success';
        }
        return value;
    }
    function resolvedRows(rows, manifest) {
        if (!rows || typeof rows !== 'object' || Array.isArray(rows)) return rows;
        var resolved = Object.create(null);
        Object.keys(rows).forEach(function(key) {
            var row = rows[key], known = manifest[key];
            if (row && row.sentence_idx === undefined && known && coordinate(row.token_order, 0) &&
                Number(row.token_order) === Number(known.token_order)) {
                row = Object.assign({}, row, {sentence_idx: known.sentence_idx});
            }
            resolved[key] = row;
        });
        return resolved;
    }
    function committedRows(rows) {
        if (!rows || typeof rows !== 'object' || Array.isArray(rows)) return false;
        var keys = Object.keys(rows);
        return keys.length > 0 && keys.every(function(key) {
            var row = rows[key];
            return /^\d+$/.test(key) && row && typeof row === 'object' && !Array.isArray(row) &&
                producedFields(row) && coordinate(row.token_order, 0) && coordinate(row.sentence_idx, 1);
        });
    }
    function producedFields(row) {
        var fields = ['trans', 'WordDestination', 'word_translation', 'ipa', 'morph', 'pos', 'gender', 'lemma'];
        var present = fields.filter(function(key) { return Object.prototype.hasOwnProperty.call(row, key); });
        return present.length > 0 && present.every(function(key) { return typeof row[key] === 'string'; });
    }
    function coordinate(value, minimum) {
        return (typeof value === 'number' || (typeof value === 'string' && value.trim() !== '')) &&
            Number.isInteger(Number(value)) && Number(value) >= minimum;
    }
    function transition(state, phase, message) {
        var allowed = {
            pending: ['applying', 'failed', 'uncertain', 'skipped'],
            applying: ['succeeded', 'uncertain'],
            failed: ['idle'], uncertain: ['idle'], succeeded: ['idle'], skipped: ['idle']
        };
        if (!allowed[state.phase] || allowed[state.phase].indexOf(phase) === -1) {
            throw new Error('Invalid Re-word transition: ' + state.phase + ' -> ' + phase);
        }
        return {phase: phase, message: message || ''};
    }
    function title(base, state) {
        var suffix = {pending: 'Rewording...', applying: 'Rewording...',
            failed: 'Re-word failed', uncertain: 'Re-word needs attention', skipped: 'Re-word skipped'}[state.phase];
        if (!suffix) return base;
        return String(base).replace(/ - Ready$/, '') + ' - ' + suffix;
    }
    function create(options) {
        var requests = Object.create(null);
        function snapshot() {
            var request = requests[options.session()];
            return request ? request.state : {phase: 'idle', message: ''};
        }
        function active(request) {
            return requests[request.origin.session] === request && options.session() === request.origin.session;
        }
        function publish(request, phase, message) {
            request.state = transition(request.state, phase, message);
            if (active(request)) options.project(request.state);
        }
        function settle(request, phase, message) {
            publish(request, phase, message);
            var type = {succeeded: 'success', skipped: 'warning'}[phase] || 'error';
            if (active(request)) options.notify(message, type);
        }
        function apply(request, result) {
            publish(request, 'applying');
            return Promise.resolve().then(function () {
                if (!active(request)) return false;
                return Promise.resolve(options.apply(result, request.origin)).then(function() { return true; });
            }).then(function (applied) {
                if (applied) settle(request, 'succeeded', 'Re-word completed for ' + request.origin.count + ' rows');
                else publish(request, 'uncertain', 'Re-word saved; refresh its originating view to see the result.');
            }, function (error) {
                settle(request, 'uncertain', 'Re-word saved; view refresh failed: ' + options.error(error));
            });
        }
        function receive(request, result) {
            if (result.outcome === 'unknown') {
                settle(request, 'uncertain', 'Re-word result unknown; the server may still be processing. ' + options.error(result));
                return;
            }
            if (result.outcome === 'skipped') {
                settle(request, 'skipped', 'Re-word skipped: ' + options.error(result));
                return;
            }
            if (!result.ok) {
                settle(request, 'failed', 'Re-word failed: ' + options.error(result));
                return;
            }
            return apply(request, result);
        }
        function submit(origin, send) {
            var previous = requests[origin.session];
            if (previous && busy(previous.state)) return previous.promise;
            if (previous && previous.state.phase === 'uncertain') {
                options.project(previous.state);
                return Promise.resolve();
            }
            var request = {origin: origin, state: {phase: 'pending', message: ''}};
            requests[origin.session] = request;
            options.project(request.state);
            request.promise = Promise.resolve().then(send).then(function (result) {
                return receive(request, result);
            }, function (error) {
                settle(request, 'uncertain', 'Re-word result unknown; the server may still be processing. ' + options.error(error));
            });
            return request.promise;
        }
        function dismiss() {
            var request = requests[options.session()];
            if (!request || ['failed', 'uncertain', 'skipped'].indexOf(request.state.phase) === -1) return;
            publish(request, 'idle');
        }
        function observe(origin, send) {
            var previous = requests[origin.session];
            if (previous && busy(previous.state)) {
                var existing = previous.origin.targets.target_coordinates || [];
                if (targetIdentity(existing) !== targetIdentity(origin.targets.target_coordinates)) {
                    return Promise.reject(new Error('Re-word is pending for a different occurrence; refresh remains available.'));
                }
            }
            return submit(origin, send).then(snapshot);
        }
        return {submit: submit, snapshot: snapshot, dismiss: dismiss, observe: observe};
    }
    function targetIdentity(targets) {
        return (targets || []).map(function(target) {
            var lemma = target && (target.target_lemma || target.lemma)
                ? String(target.target_lemma || target.lemma).trim().toLowerCase()
                : '';
            return Number(target.sentence_idx) + ':' + Number(target.token_order) + ':' + lemma;
        }).sort().join(',');
    }
    window.RewordOperation = {create: create, busy: busy, title: title, error: error, safeText: safeText, response: response};
})();
