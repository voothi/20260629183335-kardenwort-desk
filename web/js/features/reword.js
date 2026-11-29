/** Request-owned Re-word lifecycle; effects stay at the browser boundary. */
(function () {
    'use strict';
    function busy(state) {
        return state.phase === 'pending' || state.phase === 'applying';
    }
    function transition(state, phase, message) {
        var allowed = {
            pending: ['applying', 'failed', 'uncertain'],
            applying: ['succeeded', 'uncertain'],
            failed: ['idle'], uncertain: ['idle'], succeeded: ['idle']
        };
        if (!allowed[state.phase] || allowed[state.phase].indexOf(phase) === -1) {
            throw new Error('Invalid Re-word transition: ' + state.phase + ' -> ' + phase);
        }
        return {phase: phase, message: message || ''};
    }
    function title(base, state) {
        var suffix = {pending: 'Rewording...', applying: 'Rewording...',
            failed: 'Re-word failed', uncertain: 'Re-word needs attention'}[state.phase];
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
            if (active(request)) options.notify(message, phase === 'succeeded' ? 'success' : 'error');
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
            if (!request || ['failed', 'uncertain'].indexOf(request.state.phase) === -1) return;
            publish(request, 'idle');
        }
        return {submit: submit, snapshot: snapshot, dismiss: dismiss};
    }
    window.RewordOperation = {create: create, busy: busy, title: title};
})();
