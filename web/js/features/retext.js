/** Re-text result contracts and request ownership; host supplies all I/O. */
(function () {
    'use strict';
    var invalid = 'Retext failed: invalid sentence translation payload from server';
    function unwrap(value) {
        var data = value && value.data ? value.data : value;
        return data && data.data ? data.data : data;
    }
    function mapping(sentences, manifest) {
        assertMapping(sentences);
        var offset = Object.prototype.hasOwnProperty.call(sentences, '0') ? 1 : 0;
        var result = Object.create(null);
        Object.keys(sentences).forEach(function(key) {
            if (['FULL_TEXT', 'PADDED'].indexOf(key) !== -1) return;
            if (!/^(?:0|[1-9]\d*)$/.test(key) || typeof sentences[key] !== 'string') throw new Error(invalid);
            result[Number(key) + offset] = sentences[key];
        });
        var indices = Object.keys(result).map(Number).sort(function(a,b) { return a-b; });
        if (JSON.stringify(indices) !== JSON.stringify(manifest)) throw new Error(invalid);
        return result;
    }
    function assertMapping(sentences) {
        if (!sentences || typeof sentences !== 'object' || Array.isArray(sentences)) throw new Error(invalid);
    }
    function sentenceManifest(indices) {
        return indices.filter(function(index, position) {
            return Number.isInteger(index) && index > 0 && indices.indexOf(index) === position;
        }).sort(function(a,b) { return a-b; });
    }
    function wrongOrigin(payload, origin) {
        if (payload.session_zid !== undefined && payload.session_zid !== origin.session) return true;
        return payload.retext_request_id != null && payload.retext_request_id !== origin.id;
    }
    function committedFailure(payload, origin) {
        var details = payload.details;
        if (!details || details.committed !== true || details.session_zid !== origin.session) return false;
        return typeof details.fingerprint === 'string' && details.fingerprint.length > 0;
    }
    function text(payload) {
        if (typeof payload.translatedText === 'string') return payload.translatedText;
        if (typeof payload.translated_text === 'string') return payload.translated_text;
        throw new Error(invalid);
    }
    function classify(response, origin) {
        var payload = unwrap(response);
        if (mismatched(payload,origin)) return {phase:'unknown', message:'Re-text acknowledgement origin is unknown.'};
        if (committedFailure(payload, origin)) return {phase:'saved_view_failed', payload:payload};
        if (response.nonJson) return {phase:'unknown',message:invalid + '; result unknown.'};
        if (rejected(response,payload)) return {phase:'failed', payload:payload};
        if (payload.status === 'skipped') return {phase:'skipped', payload:payload};
        if (!acknowledged(response,payload)) return {phase:'unknown',message:'Re-text acknowledgement is unknown.'};
        return validated(payload, origin);
    }
    function mismatched(payload,origin) {
        if (!payload || wrongOrigin(payload,origin)) return true;
        return payload.details && payload.details.committed === true && wrongOrigin(payload.details,origin);
    }
    function rejected(response,payload) { return !response.ok || payload.status === 'error' || payload.ok === false; }
    function acknowledged(response,payload) {
        return payload.status === 'success' || payload.ok === true || (response.data && response.data.status === 'success');
    }
    function validated(payload, origin) {
        try {
            return {phase:'committed', payload:payload, sentences:mapping(payload.sentences, origin.manifest), text:text(payload)};
        } catch (error) {
            return {phase:'unknown', message:error.message + '; result unknown. Refresh the committed view before retrying.'};
        }
    }
    function transition(state, phase, message) {
        var allowed = {saving:['pending','failed'], pending:['applying','failed','unknown','skipped','saved_view_failed'],
            applying:['succeeded','saved_view_failed'], saved_view_failed:['applying'], unknown:['unknown'],
            succeeded:[], failed:[], skipped:[]};
        if ((allowed[state.phase] || []).indexOf(phase) === -1) throw new Error('Invalid Re-text transition');
        return {phase:phase, message:message || ''};
    }
    function busy(state) { return ['saving','pending','applying'].indexOf(state.phase) !== -1; }
    function blocked(state) { return busy(state) || ['unknown','saved_view_failed'].indexOf(state.phase) !== -1; }
    function create(options) {
        var request = null, sequence = 0;
        function active(item) { return request === item && options.current(item.origin); }
        function publish(item, phase, message) {
            item.state = transition(item.state,phase,message);
            if (active(item)) options.project(item.state);
        }
        function notify(item, kind) {
            if (active(item)) options.notify(item.state.message,kind);
        }
        function finish(item, result) {
            var messages = {failed:'Re-text failed: ', skipped:'Re-text skipped: ',
                saved_view_failed:'Re-text saved; view refresh required: '};
            var message = result.message || (messages[result.phase] + options.error(result.payload));
            publish(item,result.phase,message);
            notify(item,result.phase === 'skipped' ? 'warning' : 'error');
        }
        function apply(item, result) {
            publish(item,'applying','Applying saved translation...');
            return Promise.resolve().then(function() {
                if (!active(item)) return;
                return options.apply(result,item.origin);
            }).then(function() {
                if (!active(item)) return;
                publish(item,'succeeded','Retext completed');
                notify(item,'success');
            },function(error) {
                finish(item,{phase:'saved_view_failed',message:'Re-text saved; view refresh failed: ' + options.error(error)});
            });
        }
        function receive(item, response) {
            if (!active(item)) return;
            var result = classify(response,item.origin);
            if (result.phase === 'committed') return apply(item,result);
            finish(item,result);
        }
        function send(item) {
            publish(item,'pending','Retexting session...');
            return Promise.resolve().then(function() { return options.send(item.origin); }).then(function(response) {
                return receive(item,response);
            },function(error) {
                finish(item,{phase:'unknown',message:'Re-text result unknown; server work may still be active. ' + options.error(error)});
            });
        }
        function settled(item) {
            if (['succeeded','skipped'].indexOf(item.state.phase) !== -1) return item.state;
            throw {message:item.state.message, unknown:item.state.phase === 'unknown', committed:item.state.phase === 'saved_view_failed'};
        }
        function submit() {
            if (request && active(request) && blocked(request.state)) return repeat(request);
            var origin = options.capture();
            origin.id = options.client + ':' + (++sequence);
            var item = {origin:origin,state:{phase:'saving',message:'Saving before Re-text...'}};
            request = item;
            options.project(item.state);
            item.promise = Promise.resolve().then(options.save).then(function() {
                if (!active(item)) return;
                return send(item);
            },function(error) { finish(item,{phase:'failed',message:'Re-text stopped because Save failed: ' + options.error(error)}); })
              .then(function() { return settled(item); });
            item.promise.catch(function(error) { options.observe(error); });
            return item.promise;
        }
        function repeat(item) {
            options.project(item.state,item.origin);
            if (!busy(item.state)) notify(item,'error');
            return item.promise;
        }
        function refresh() {
            var item = request;
            if (!item || !active(item)) return Promise.resolve();
            return Promise.resolve().then(options.save).then(function() { return options.read(item.origin); }).then(function(response) {
                if (!active(item)) return;
                var result = options.recovery(response,item.origin);
                if (item.state.phase === 'saved_view_failed') return apply(item,result);
                options.apply(result,item.origin);
                options.notify('View refreshed; Re-text status is unchanged.','info');
            }).catch(function(error) {
                if (active(item)) options.notify('Re-text view refresh failed: ' + options.error(error),'error');
            });
        }
        function ignoreStream(data) {
            if (!data || typeof data.retext_request_id !== 'string') return false;
            if (data.retext_request_id.indexOf(options.client + ':') === 0) return true;
            return request && active(request) && blocked(request.state);
        }
        function dismiss() {
            if (request && active(request)) options.dismiss();
        }
        return {submit:submit,refresh:refresh,ignoreStream:ignoreStream,dismiss:dismiss};
    }
    window.RetextOperation = {create:create,mapping:mapping,classify:classify,text:text,unwrap:unwrap,
        sentenceManifest:sentenceManifest,busy:busy,transition:transition};
})();
