
/**
 * @file sse.js
 * Client-side Server-Sent Events (SSE) streaming bridge.
 * Connects EventSource to /api/v1/events?session=<zid>, routes deltas to store,
 * and maintains connection status indicators in #session-header.
 */

/**
 * @typedef {{type: 'ping'|'heartbeat'|'connected'|'disconnected'|'resync_required'}} ConnectionEvent
 * @typedef {{type: 'provider_failover', task_type?: string, task?: string, new_provider?: string, to?: string, provider?: string}} ProviderFailoverEvent
 * @typedef {{type: 'tag_updated', row_id: string|number, status: boolean}} TagEvent
 * @typedef {(UpdatePayload & {type?: undefined})|ConnectionEvent|ProviderFailoverEvent|TagEvent} StreamEvent
 */

(function () {

    var activeEventSource = null;

    var activeConnectionOpen = false;

    var activeSessionZid = null;

    var activeServerUrl = null;

    var activeNormalizedServer = null;

    var activeToken = '';

    var activeExplicitToken = null;

    var activeInitialLiveToken = '';

    var connectionCounter = 0;

    var activeConnectionId = 0;

    var reconnectTimer = null;

    var reconnectBackoffMs = 1000;

    var persistedResumeState = null;

    var eventSubscribers = [];

    var MAX_RETRY_DELAY_MS = 16000;

    var MAX_POISON_RETRIES = 1;

    function isTransientHttpStatus(status) {
        return status === 429 || status === 500 || status === 502 || status === 503 || status === 504;
    }

    function parseRetryAfterMs(headers, defaultDelayMs) {
        if (!headers || typeof headers.get !== 'function') return defaultDelayMs;
        var raw = headers.get('Retry-After');
        if (!raw) return defaultDelayMs;
        var trimmed = String(raw).trim();
        var seconds = Number(trimmed);
        if (isFinite(seconds) && seconds >= 0) {
            return Math.min(Math.max(Math.round(seconds * 1000), 0), MAX_RETRY_DELAY_MS);
        }
        var parsedDate = Date.parse(trimmed);
        if (!isNaN(parsedDate)) {
            return Math.min(Math.max(parsedDate - Date.now(), 0), MAX_RETRY_DELAY_MS);
        }
        return defaultDelayMs;
    }

    function disposeAttempt(attempt) {
        if (!attempt || attempt.disposed) return;
        attempt.disposed = true;
        if (attempt.reader) {
            var reader = attempt.reader;
            attempt.reader = null;
            try {
                var cancelResult = reader.cancel();
                if (cancelResult && typeof cancelResult.catch === 'function') {
                    cancelResult.catch(noop);
                }
            } catch (e) {
                console.debug('[SSE] Reader cancel error ignored during dispose:', e);
            }
        }
        if (attempt.controller) {
            var ctrl = attempt.controller;
            attempt.controller = null;
            try { ctrl.abort(); } catch (e) {
                console.debug('[SSE] AbortController abort error ignored during dispose:', e);
            }
        }
    }

    function readLiveGlobalToken() {
        var resolved = (window.getApiToken ? window.getApiToken() : window.API_TOKEN) || '';
        return String(resolved);
    }

    function buildTokenResolver(explicitToken) {
        var initialLive = readLiveGlobalToken();
        var pinned = (explicitToken !== undefined && explicitToken !== null) ? String(explicitToken) : null;
        return function resolveAttemptToken() {
            var live = readLiveGlobalToken();
            if (pinned !== null) {
                if (live && live !== initialLive) return live;
                return pinned;
            }
            return live;
        };
    }

    function authenticatedSource(urlOrBuilder, tokenOrResolver, opts) {
        var resolveUrl = typeof urlOrBuilder === 'function'
            ? urlOrBuilder
            : function() { return urlOrBuilder; };
        var resolveToken = typeof tokenOrResolver === 'function'
            ? tokenOrResolver
            : buildTokenResolver(tokenOrResolver);
        var source = {readyState: 0, onopen: null, onerror: null, onmessage: null, __isAuthenticatedSource: true};
        var activeAttempt = null, timer = null, closed = false, terminalStopped = false;
        var delay = 1000, attemptId = 0, consecutiveHandlerFailures = 0;
        var listeners = {};
        function clearAttemptTimer() {
            if (timer !== null) {
                clearTimeout(timer);
                timer = null;
            }
        }
        source.addEventListener = function(type, listener) {
            (listeners[type] = listeners[type] || []).push(listener);
        };
        source.hasPendingReconnect = function() {
            return !closed && !terminalStopped && timer !== null;
        };
        source.canAccelerateReconnect = source.hasPendingReconnect;
        source.isTerminal = function() {
            return terminalStopped;
        };
        source.close = function() {
            closed = true;
            terminalStopped = true;
            attemptId++;
            source.readyState = 2;
            clearAttemptTimer();
            disposeAttempt(activeAttempt);
            activeAttempt = null;
        };
        source.reconnectNow = function(force) {
            if (closed || source.readyState === 1) return;
            if (!force && (terminalStopped || timer === null)) return;
            terminalStopped = false;
            consecutiveHandlerFailures = 0;
            clearAttemptTimer();
            delay = 1000;
            attemptId++;
            disposeAttempt(activeAttempt);
            activeAttempt = null;
            start();
        };
        function failed(attempt, error) {
            disposeAttempt(attempt);
            if (closed || !attempt || attempt.id !== attemptId) return;
            if (activeAttempt === attempt) activeAttempt = null;
            var err = error || new Error('Event stream failed');
            if (err.isHandlerError) {
                consecutiveHandlerFailures += 1;
                if (consecutiveHandlerFailures > MAX_POISON_RETRIES) {
                    err.terminal = true;
                    err.isPoison = true;
                }
            }
            if (err.terminal) {
                terminalStopped = true;
                source.readyState = 2;
                clearAttemptTimer();
            } else {
                source.readyState = 0;
            }
            if (source.onerror) source.onerror(err);
            if (!err.terminal && !closed && !terminalStopped && attempt.id === attemptId) {
                var nextDelay = typeof err.retryDelayMs === 'number' ? err.retryDelayMs : delay;
                timer = setTimeout(start, nextDelay);
                delay = Math.min(Math.max(delay * 2, nextDelay), MAX_RETRY_DELAY_MS);
            }
        }
        function consume(attempt, reader) {
            attempt.reader = reader;
            var decoder = new TextDecoder('utf-8'), buffer = '', data = [], eventType = 'message';
            function isStale() {
                return closed || attempt.disposed || attempt.id !== attemptId;
            }
            function dispatch() {
                if (!data.length || isStale()) return;
                var event = {data: data.join('\n')};
                if (eventType === 'message' && source.onmessage) source.onmessage(event);
                if (isStale()) return;
                (listeners[eventType] || []).forEach(function(listener) { listener(event); });
                consecutiveHandlerFailures = 0;
            }
            function line(value) {
                value = value.replace(/\r$/, '');
                if (!value) {
                    dispatch();
                    data = [];
                    eventType = 'message';
                } else if (value.indexOf('data:') === 0) {
                    data.push(value.slice(5).replace(/^ /, ''));
                } else if (value.indexOf('event:') === 0) {
                    eventType = value.slice(6).replace(/^ /, '');
                }
            }
            function read() {
                if (isStale()) {
                    disposeAttempt(attempt);
                    return Promise.resolve();
                }
                return reader.read().then(function(chunk) {
                    if (isStale()) {
                        disposeAttempt(attempt);
                        return;
                    }
                    if (chunk.done) throw new Error('Event stream closed');
                    buffer += decoder.decode(chunk.value, {stream: true});
                    var lines = buffer.split('\n');
                    buffer = lines.pop();
                    lines.forEach(line);
                    return read();
                });
            }
            return read();
        }
        function start() {
            if (closed || terminalStopped) return;
            timer = null;
            disposeAttempt(activeAttempt);
            var myAttempt = {id: ++attemptId, controller: null, reader: null, disposed: false};
            activeAttempt = myAttempt;
            if (typeof AbortController === 'undefined' || typeof TextDecoder === 'undefined' || typeof fetch !== 'function') {
                var unavailable = new Error('Authenticated event streaming is unavailable in this host');
                unavailable.terminal = true;
                failed(myAttempt, unavailable);
                return;
            }
            myAttempt.controller = new AbortController();
            var attemptToken = resolveToken();
            var targetUrl = resolveUrl();
            if (activeEventSource === source) activeToken = attemptToken;
            var options = {headers: {'Accept': 'text/event-stream', 'X-API-Token': attemptToken}, cache: 'no-store'};
            options.signal = myAttempt.controller.signal;
            Promise.resolve().then(function() { return fetch(targetUrl, options); }).then(function(response) {
                if (closed || myAttempt.disposed || myAttempt.id !== attemptId) {
                    if (response && response.body && typeof response.body.getReader === 'function') {
                        try {
                            var staleReader = response.body.getReader();
                            var staleCancel = staleReader.cancel();
                            if (staleCancel && typeof staleCancel.catch === 'function') staleCancel.catch(noop);
                        } catch (e) {
                            console.debug('[SSE] Stale response reader cancel ignored:', e);
                        }
                    }
                    disposeAttempt(myAttempt);
                    return;
                }
                if (!response || !response.ok) {
                    var status = response && typeof response.status === 'number' ? response.status : 0;
                    var httpErr = new Error('Authenticated event stream unavailable' + (status ? ' (' + status + ')' : ''));
                    if (isTransientHttpStatus(status)) {
                        httpErr.terminal = false;
                        httpErr.retryDelayMs = parseRetryAfterMs(response && response.headers, delay);
                    } else {
                        httpErr.terminal = true;
                    }
                    throw httpErr;
                }
                if (!response.body || !response.body.getReader || typeof TextDecoder === 'undefined') {
                    var capErr = new Error('Authenticated event stream body reader unavailable');
                    capErr.terminal = true;
                    throw capErr;
                }
                source.readyState = 1;
                delay = 1000;
                if (source.onopen) source.onopen({});
                return consume(myAttempt, response.body.getReader());
            }).catch(function(error) {
                failed(myAttempt, error);
            });
        }
        if (opts && opts.immediate) {
            start();
        } else {
            timer = setTimeout(start, 0);
        }
        return source;
    }

    function fnv1aHex(input) {
        var h1 = 0x811c9dc5;
        var h2 = 0x01000193;
        var text = String(input || '');
        for (var i = 0; i < text.length; i++) {
            var code = text.charCodeAt(i);
            h1 ^= code;
            h1 = Math.imul(h1, 0x01000193) >>> 0;
            h2 ^= (code + (i & 0xff));
            h2 = Math.imul(h2, 0x85ebca6b) >>> 0;
        }
        return ('00000000' + h1.toString(16)).slice(-8) + ('00000000' + h2.toString(16)).slice(-8);
    }

    function buildHubKey(normalizedBase, effectiveToken) {
        return fnv1aHex(String(normalizedBase || '') + '\0' + String(effectiveToken || ''));
    }

    function canUseSharedHub(effectiveToken) {
        if (!effectiveToken) return false;
        if (typeof BroadcastChannel !== 'function') return false;
        if (typeof navigator === 'undefined' || !navigator.locks || typeof navigator.locks.request !== 'function') {
            return false;
        }
        if (typeof window === 'undefined' || !window.location) return false;
        return window.location.protocol === 'http:' || window.location.protocol === 'https:';
    }

    function buildMultiplexSseUrl(normalizedBase, primaryZid, sessionList, streamId) {
        var base = normalizedBase ? normalizedBase : '';
        var url = base + '/api/v1/events?session=' + encodeURIComponent(primaryZid) +
            '&stream_id=' + encodeURIComponent(streamId);
        if (sessionList.length > 1) {
            url += '&sessions=' + sessionList.map(encodeURIComponent).join(',');
        }
        return url;
    }

    function uniqueSessionList(primaryZid, followers) {
        var seen = {};
        var list = [];
        function addZid(raw) {
            var zid = String(raw || '').trim();
            if (zid && !Object.prototype.hasOwnProperty.call(seen, zid)) {
                seen[zid] = true;
                list.push(zid);
            }
        }
        addZid(primaryZid);
        followers.forEach(function(entry) { addZid(entry.sessionZid); });
        return list;
    }

    function sameSessionSet(a, b) {
        if (a.length !== b.length) return false;
        var map = {};
        for (var i = 0; i < a.length; i++) map[a[i]] = true;
        for (var j = 0; j < b.length; j++) {
            if (!Object.prototype.hasOwnProperty.call(map, b[j])) return false;
        }
        return true;
    }

    function classifyStreamEvent(rawData) {
        var data;
        try {
            data = JSON.parse(rawData);
        } catch (err) {
            console.debug('[SSE] Non-JSON event forwarded directly to active handler:', err);
            return { parseError: true, kind: 'session', targetZid: null, data: null };
        }
        if (!data || data.type === 'ping' || data.type === 'heartbeat') {
            return { parseError: false, kind: 'ignore', targetZid: null, data: data };
        }
        if (data.type === 'connected') {
            return { parseError: false, kind: 'connected', targetZid: null, data: data };
        }
        if (data.type === 'preferences_updated' || (data.type === 'resync_required' && data.scope === 'stream')) {
            return { parseError: false, kind: 'global', targetZid: null, data: data };
        }
        return { parseError: false, kind: 'session', targetZid: data.session_zid || null, data: data };
    }

    function postToBus(channel, msg) {
        if (!channel) return;
        try {
            channel.postMessage(msg);
        } catch (err) {
            console.debug('[SSE] BroadcastChannel postMessage skipped:', err);
        }
    }

    function closeBus(channel) {
        if (!channel) return;
        channel.onmessage = null;
        try {
            channel.close();
        } catch (err) {
            console.debug('[SSE] BroadcastChannel close skipped:', err);
        }
    }

    function sharedAuthenticatedSource(normalizedBase, sessionZid, tokenResolver) {
        var hubKey = buildHubKey(normalizedBase, tokenResolver());
        var lockName = 'kw-sse-leader:' + hubKey;
        var tabId = 'tab-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 10);
        var role = 'electing';
        var closed = false;
        var channel = new BroadcastChannel('kw-sse-bus:' + hubKey);
        var proxy = {
            readyState: 0,
            onopen: null,
            onerror: null,
            onmessage: null,
            __isAuthenticatedSource: true
        };
        var listeners = {};
        var transport = null;
        var releaseLock = null;
        var standbyAbort = null;
        var followers = new Map();
        var streamSeq = 0;
        var streamId = null;
        var syncedSessions = [sessionZid];
        var pendingInitialSessions = [sessionZid];
        var transportConnected = false;
        var syncInFlight = false;
        var syncDirty = false;
        var livenessTimer = null;
        var leaderTerminal = false;
        var leaderLocalPoison = false;
        var leaderHasPendingReconnect = false;
        var knownLeaderId = null;
        var pendingReconnect = null;
        var earlyMessages = [];

        function clearLivenessTimer() {
            if (livenessTimer !== null) {
                clearInterval(livenessTimer);
                livenessTimer = null;
            }
        }

        function pruneDeadFollowers() {
            if (closed || role !== 'leader') return;
            var now = Date.now();
            var changed = false;
            followers.forEach(function(entry, fId) {
                if (now - entry.lastSeen > 75000) {
                    followers.delete(fId);
                    changed = true;
                }
            });
            if (followers.size === 0) clearLivenessTimer();
            if (changed) scheduleSubscriptionSync();
        }

        function ensureLivenessTimer() {
            if (livenessTimer !== null || followers.size === 0 || closed) return;
            livenessTimer = setInterval(function() {
                pruneDeadFollowers();
                if (followers.size > 0 && role === 'leader' && !closed) {
                    postToBus(channel, { type: 'liveness_ping', leaderId: tabId, sentAt: Date.now() });
                }
            }, 30000);
        }

        function emitProxyError(message, terminal, isPoison) {
            proxy.readyState = terminal ? 2 : 0;
            if (!proxy.onerror) return;
            var err = new Error(message || 'Event stream failed');
            err.terminal = Boolean(terminal);
            err.isPoison = Boolean(isPoison);
            proxy.onerror(err);
        }

        function notifyFollowerSessionOpen(targetTabId, targetZid) {
            postToBus(channel, {
                type: 'subscribed',
                leaderId: tabId,
                tabId: targetTabId,
                sessionZid: targetZid,
                status: 'open'
            });
        }

        function notifyReconnectingForForcedReconnect(reason) {
            var message = reason || 'Reconnecting multiplexed event stream';
            transportConnected = false;
            proxy.readyState = 0;
            postToBus(channel, {
                type: 'leader_status',
                leaderId: tabId,
                status: 'reconnecting',
                message: message
            });
            emitProxyError(message, false, false);
        }

        function forceTransportReconnect(reason) {
            if (!transport || closed) return;
            notifyReconnectingForForcedReconnect(reason);
            if (transport.readyState === 1) transport.readyState = 0;
            transport.reconnectNow(true);
        }

        function handleSyncResponse(response, desired) {
            if (closed || role !== 'leader') return;
            if (response.ok) {
                syncedSessions = desired.slice();
                postToBus(channel, {
                    type: 'leader_status',
                    leaderId: tabId,
                    status: 'open',
                    sessions: syncedSessions
                });
                return;
            }
            if (response.status === 401 || response.status === 403) {
                leaderTerminal = true;
                postToBus(channel, {
                    type: 'leader_error',
                    leaderId: tabId,
                    readyState: 2,
                    terminal: true,
                    isPoison: false,
                    message: 'Authenticated event stream unauthorized (' + response.status + ')'
                });
                if (transport) transport.close();
                emitProxyError('Authenticated event stream unauthorized (' + response.status + ')', true, false);
                return;
            }
            forceTransportReconnect('Subscription sync rejected (' + response.status + ')');
        }

        function scheduleSubscriptionSync() {
            if (closed || role !== 'leader' || !transportConnected) return;
            var desired = uniqueSessionList(sessionZid, followers);
            if (sameSessionSet(desired, syncedSessions)) {
                postToBus(channel, {
                    type: 'leader_status',
                    leaderId: tabId,
                    status: 'open',
                    sessions: syncedSessions
                });
                return;
            }
            if (syncInFlight) {
                syncDirty = true;
                return;
            }
            syncInFlight = true;
            syncDirty = false;
            var syncUrl = (normalizedBase ? normalizedBase : '') + '/api/v1/events/subscriptions';
            fetch(syncUrl, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-API-Token': tokenResolver() },
                body: JSON.stringify({ stream_id: streamId, sessions: desired })
            }).then(function(response) {
                handleSyncResponse(response, desired);
            }).catch(function(err) {
                console.warn('[SSE] Subscription sync failed; reconnecting multiplexed stream:', err);
                forceTransportReconnect('Subscription sync failed; reconnecting stream');
            }).finally(function() {
                syncInFlight = false;
                if (syncDirty && !closed && role === 'leader' && transportConnected) {
                    scheduleSubscriptionSync();
                }
            });
        }

        function buildLeaderUrl() {
            var desired = uniqueSessionList(sessionZid, followers);
            streamId = 's-' + tabId + '-' + (++streamSeq);
            pendingInitialSessions = desired.slice();
            return buildMultiplexSseUrl(normalizedBase, sessionZid, desired, streamId);
        }

        function hasFollowerForZid(targetZid) {
            var found = false;
            followers.forEach(function(entry) {
                if (entry.sessionZid === targetZid) found = true;
            });
            return found;
        }

        function invokeLeaderLocalMessage(ev) {
            if (!proxy.onmessage) return;
            if (followers.size > 0) {
                try {
                    proxy.onmessage(ev);
                } catch (err) {
                    console.error('[SSE] Isolated leader local handler failure; preserving shared stream for followers:', err);
                }
                return;
            }
            proxy.onmessage(ev);
        }

        function handleLeaderMessage(ev) {
            var classified = classifyStreamEvent(ev.data);
            if (classified.parseError) {
                invokeLeaderLocalMessage(ev);
                return;
            }
            if (classified.kind === 'ignore') return;
            if (classified.kind === 'connected') {
                invokeLeaderLocalMessage(ev);
                return;
            }
            if (classified.kind === 'global') {
                postToBus(channel, { type: 'event', leaderId: tabId, targetZid: '*', rawData: ev.data });
                invokeLeaderLocalMessage(ev);
                return;
            }
            if (classified.targetZid && hasFollowerForZid(classified.targetZid)) {
                postToBus(channel, {
                    type: 'event',
                    leaderId: tabId,
                    targetZid: classified.targetZid,
                    rawData: ev.data
                });
            }
            if (!classified.targetZid || classified.targetZid === sessionZid) {
                invokeLeaderLocalMessage(ev);
            }
        }

        function handleBusAsLeader(msg) {
            if (msg.type === 'subscribe' && msg.tabId && msg.sessionZid) {
                followers.set(msg.tabId, { sessionZid: String(msg.sessionZid), lastSeen: Date.now() });
                ensureLivenessTimer();
                if (leaderLocalPoison && transport) {
                    leaderLocalPoison = false;
                    forceTransportReconnect('Reopening shared stream for follower after local leader error');
                    return;
                }
                if (transportConnected && syncedSessions.indexOf(String(msg.sessionZid)) !== -1) {
                    notifyFollowerSessionOpen(msg.tabId, String(msg.sessionZid));
                } else {
                    scheduleSubscriptionSync();
                }
                return;
            }
            if (msg.type === 'unsubscribe' && msg.tabId) {
                followers.delete(msg.tabId);
                if (followers.size === 0) clearLivenessTimer();
                scheduleSubscriptionSync();
                return;
            }
            if (msg.type === 'liveness_pong' && msg.tabId && followers.has(msg.tabId)) {
                followers.get(msg.tabId).lastSeen = Date.now();
                return;
            }
            if (msg.type === 'reconnect_request' && transport) {
                if (msg.force) {
                    forceTransportReconnect('Forced multiplexed stream reconnect');
                } else {
                    transport.reconnectNow(false);
                }
            }
        }

        function handleFollowerOpen(sessions) {
            if (Array.isArray(sessions) && sessions.indexOf(sessionZid) === -1) return;
            leaderTerminal = false;
            leaderHasPendingReconnect = false;
            if (proxy.readyState !== 1) {
                proxy.readyState = 1;
                if (proxy.onopen) proxy.onopen({});
            }
        }

        function handleFollowerErrorMsg(msg) {
            leaderTerminal = Boolean(msg.terminal);
            leaderHasPendingReconnect = !leaderTerminal && msg.readyState === 0;
            proxy.readyState = typeof msg.readyState === 'number' ? msg.readyState : (leaderTerminal ? 2 : 0);
            if (!proxy.onerror) return;
            var err = new Error(msg.message || 'Event stream failed');
            err.terminal = leaderTerminal;
            err.isPoison = Boolean(msg.isPoison);
            proxy.onerror(err);
        }

        function handleBusAsFollower(msg) {
            if (msg.type === 'leader_elected' && msg.leaderId) {
                knownLeaderId = msg.leaderId;
                leaderTerminal = false;
                if (proxy.readyState === 1) emitProxyError('Switching SSE stream leader', false, false);
                postToBus(channel, { type: 'subscribe', tabId: tabId, sessionZid: sessionZid });
                return;
            }
            if (msg.type === 'leader_closing') {
                if (knownLeaderId && msg.leaderId && msg.leaderId !== knownLeaderId) return;
                emitProxyError('Leader tab closed; switching stream leader', false, false);
                return;
            }
            if (msg.type === 'subscribed' && msg.tabId === tabId && msg.sessionZid === sessionZid) {
                knownLeaderId = msg.leaderId || knownLeaderId;
                handleFollowerOpen(null);
                return;
            }
            if (msg.type === 'leader_status' && msg.status === 'reconnecting') {
                knownLeaderId = msg.leaderId || knownLeaderId;
                leaderTerminal = false;
                leaderHasPendingReconnect = true;
                emitProxyError(msg.message || 'Reconnecting multiplexed event stream', false, false);
                return;
            }
            if (msg.type === 'leader_status' && msg.status === 'open') {
                knownLeaderId = msg.leaderId || knownLeaderId;
                handleFollowerOpen(msg.sessions);
                return;
            }
            if (msg.type === 'leader_error') {
                knownLeaderId = msg.leaderId || knownLeaderId;
                handleFollowerErrorMsg(msg);
                return;
            }
            if (msg.type === 'event' && (msg.targetZid === '*' || msg.targetZid === sessionZid)) {
                if (proxy.onmessage) {
                    try {
                        proxy.onmessage({ data: msg.rawData });
                    } catch (err) {
                        console.error('[SSE] Follower local event handler failed:', err);
                    }
                }
                return;
            }
            if (msg.type === 'liveness_ping') {
                postToBus(channel, { type: 'liveness_pong', tabId: tabId, sessionZid: sessionZid });
            }
        }

        channel.onmessage = function(ev) {
            var msg = ev && ev.data;
            if (closed || !msg || msg.leaderId === tabId) return;
            if (role === 'electing') {
                earlyMessages.push(msg);
                return;
            }
            if (role === 'leader') {
                handleBusAsLeader(msg);
            } else if (role === 'follower') {
                handleBusAsFollower(msg);
            }
        };

        function attachTransport(forceImmediate) {
            transport = authenticatedSource(buildLeaderUrl, tokenResolver, { immediate: true, force: Boolean(forceImmediate) });
            Object.keys(listeners).forEach(function(type) {
                listeners[type].forEach(function(fn) { transport.addEventListener(type, fn); });
            });
            transport.onopen = function() {
                if (closed || role !== 'leader') return;
                transportConnected = true;
                syncedSessions = pendingInitialSessions.slice();
                proxy.readyState = 1;
                postToBus(channel, {
                    type: 'leader_status',
                    leaderId: tabId,
                    status: 'open',
                    sessions: syncedSessions
                });
                if (proxy.onopen) proxy.onopen({});
                scheduleSubscriptionSync();
            };
            transport.onerror = function(err) {
                if (closed || role !== 'leader') return;
                transportConnected = false;
                proxy.readyState = transport.readyState;
                var isLocalHandlerFault = Boolean(err && (err.isHandlerError || err.isPoison));
                if (isLocalHandlerFault) {
                    leaderLocalPoison = Boolean(err && err.isPoison);
                } else {
                    postToBus(channel, {
                        type: 'leader_error',
                        leaderId: tabId,
                        readyState: transport.readyState,
                        terminal: Boolean(err && err.terminal),
                        isPoison: false,
                        message: (err && err.message) || 'Event stream failed'
                    });
                }
                if (proxy.onerror) proxy.onerror(err);
            };
            transport.onmessage = function(ev) {
                if (closed || role !== 'leader') return;
                handleLeaderMessage(ev);
            };
        }

        function flushEarlyMessages(handler) {
            if (!earlyMessages.length) return;
            var queued = earlyMessages.slice();
            earlyMessages.length = 0;
            queued.forEach(handler);
        }

        function becomeLeader() {
            role = 'leader';
            standbyAbort = null;
            if (proxy.readyState === 1) emitProxyError('Promoted to stream leader; resynchronizing', false, false);
            flushEarlyMessages(handleBusAsLeader);
            var req = pendingReconnect;
            pendingReconnect = null;
            var forceInit = Boolean(req && req.force);
            if (forceInit) proxy.recoveryMode = 'committed';
            attachTransport(forceInit);
            postToBus(channel, { type: 'leader_elected', leaderId: tabId });
            return new Promise(function(resolve) { releaseLock = resolve; });
        }

        function activateDirectLeaderFallback(reason) {
            role = 'leader';
            standbyAbort = null;
            if (proxy.readyState === 1) emitProxyError(reason || 'Fallback to direct stream; resynchronizing', false, false);
            flushEarlyMessages(handleBusAsLeader);
            attachTransport();
            if (pendingReconnect) {
                var req = pendingReconnect;
                pendingReconnect = null;
                if (req.force) {
                    forceTransportReconnect('Pending forced reconnect after lock fallback');
                } else {
                    transport.reconnectNow(false);
                }
            }
        }

        function requestStandbyLock() {
            if (closed || typeof AbortController === 'undefined') return;
            standbyAbort = new AbortController();
            navigator.locks.request(lockName, { signal: standbyAbort.signal }, function(lock) {
                if (closed || role === 'closed' || !lock) return;
                return becomeLeader();
            }).catch(function(err) {
                if (err && err.name === 'AbortError') {
                    console.debug('[SSE] Standby Web Lock request aborted on close');
                    return;
                }
                console.warn('[SSE] Standby lock acquisition failed; falling back to direct stream:', err);
                if (!closed && role === 'follower') {
                    activateDirectLeaderFallback('Standby lock fallback; resynchronizing');
                }
            });
        }

        function becomeFollower() {
            role = 'follower';
            proxy.recoveryMode = 'committed';
            flushEarlyMessages(handleBusAsFollower);
            postToBus(channel, { type: 'subscribe', tabId: tabId, sessionZid: sessionZid });
            requestStandbyLock();
            if (pendingReconnect) {
                var req = pendingReconnect;
                pendingReconnect = null;
                if (req.force) postToBus(channel, { type: 'reconnect_request', tabId: tabId, force: true });
            }
        }

        navigator.locks.request(lockName, { ifAvailable: true }, function(lock) {
            if (closed || role === 'closed') return;
            if (lock) return becomeLeader();
            becomeFollower();
        }).catch(function(err) {
            console.warn('[SSE] Hub lock election failed; falling back to direct stream:', err);
            if (!closed && role === 'electing') {
                activateDirectLeaderFallback('Hub lock election fallback; resynchronizing');
            }
        });

        proxy.addEventListener = function(type, listener) {
            (listeners[type] = listeners[type] || []).push(listener);
            if (transport) transport.addEventListener(type, listener);
        };
        proxy.hasPendingReconnect = function() {
            if (role === 'leader' && transport) return transport.hasPendingReconnect();
            if (role === 'follower') return leaderHasPendingReconnect;
            return false;
        };
        proxy.canAccelerateReconnect = proxy.hasPendingReconnect;
        proxy.isTerminal = function() {
            if (closed) return true;
            if (role === 'leader' && transport) return transport.isTerminal();
            if (role === 'follower') return leaderTerminal;
            return false;
        };
        proxy.getRole = function() { return role; };
        proxy.getStreamId = function() { return streamId; };
        proxy.flushEarlyMessages = function() {
            if (closed || role === 'electing' || role === 'closed') return;
            flushEarlyMessages(role === 'follower' ? handleBusAsFollower : handleBusAsLeader);
        };
        Object.defineProperty(proxy, 'pendingReconnect', {
            get: function() { return pendingReconnect; },
            enumerable: true,
            configurable: true
        });
        proxy.reconnectNow = function(force) {
            if (closed) return;
            if (role === 'electing') {
                pendingReconnect = { force: Boolean(force) };
                return;
            }
            if (role === 'leader' && transport) {
                if (force && (proxy.readyState === 1 || transport.readyState === 1)) {
                    forceTransportReconnect('Forced multiplexed stream reconnect');
                    return;
                }
                transport.reconnectNow(Boolean(force));
                return;
            }
            if (role === 'follower' && (force || leaderHasPendingReconnect)) {
                postToBus(channel, { type: 'reconnect_request', tabId: tabId, force: Boolean(force) });
            }
        };
        proxy.close = function() {
            if (closed) return;
            var prevRole = role;
            closed = true;
            role = 'closed';
            proxy.readyState = 2;
            clearLivenessTimer();
            if (standbyAbort) {
                try { standbyAbort.abort(); } catch (err) {
                    console.debug('[SSE] Standby AbortController abort skipped:', err);
                }
                standbyAbort = null;
            }
            if (transport) {
                transport.close();
                transport = null;
            }
            if (prevRole === 'leader') {
                postToBus(channel, { type: 'leader_closing', leaderId: tabId });
            } else if (prevRole === 'follower') {
                postToBus(channel, { type: 'unsubscribe', tabId: tabId });
            }
            closeBus(channel);
            channel = null;
            if (releaseLock) {
                var unlock = releaseLock;
                releaseLock = null;
                unlock();
            }
        };
        return proxy;
    }

    function resolveEffectiveToken(token) {
        if (token !== undefined && token !== null) return String(token);
        return readLiveGlobalToken();
    }

    function createSource(url, token) {
        var effectiveToken = resolveEffectiveToken(token);
        return effectiveToken ? authenticatedSource(url, buildTokenResolver(token)) : new EventSource(url);
    }

    function clearReconnectTimer() {
        if (reconnectTimer !== null) {
            clearTimeout(reconnectTimer);
            reconnectTimer = null;
        }
    }

    function noop() {}

    function releaseSource(es) {
        if (!es) return;
        es.onopen = noop;
        es.onerror = noop;
        es.onmessage = noop;
        try { es.close(); } catch (e) { console.warn('[SSE] Error closing active EventSource:', e); }
    }

    function normalizeServerBase(serverUrl, bootstrapSession) {
        var base = (serverUrl || '').replace(/\/+$/, '');
        if (base === 'null' || base.indexOf('about:') === 0) base = '';
        if (!base && (!bootstrapSession || bootstrapSession.server_enabled !== false)) {
            if (window.location && (window.location.protocol === 'http:' || window.location.protocol === 'https:')) {
                base = (window.location.origin || '').replace(/\/+$/, '');
            }
        }
        return base;
    }

    function currentDocumentZid(fallback) {
        var el = typeof document !== 'undefined' && document.getElementById ? document.getElementById('session-zid') : null;
        var zid = el ? (el.textContent || el.innerText || '').trim() : '';
        return zid || fallback || '';
    }

    function subscribe(listener) {
        if (typeof listener !== 'function') {
            throw new TypeError('SSE event subscriber must be a function');
        }
        if (eventSubscribers.indexOf(listener) === -1) {
            eventSubscribers.push(listener);
        }
        return function unsubscribe() {
            var idx = eventSubscribers.indexOf(listener);
            if (idx !== -1) eventSubscribers.splice(idx, 1);
        };
    }

    function notifyEventSubscribers(data) {
        var snapshot = eventSubscribers.slice();
        for (var i = 0; i < snapshot.length; i++) {
            snapshot[i](data);
        }
    }

    function invalidateMembership() {
        if (window.invalidateStreamMembership) window.invalidateStreamMembership();
    }

    /**
     * Updates the SSE connection status badge in #session-header
     * @param {'connected'|'reconnecting'|'disconnected'|'error'} status
     */
    function updateConnectionIndicator(status) {
        var w = (window);
        var header = document.getElementById('session-header');
        var indicator = document.getElementById('sse-status-indicator');

        if (!indicator) {
            indicator = document.createElement('span');
            indicator.id = 'sse-status-indicator';
            indicator.className = 'kw-sse-status';
            var tabs = document.querySelector('.kw-workspace-tab-bar .kw-tab-track');
            (header || (tabs && tabs.parentNode) || document.body).appendChild(indicator);
        }

        if (indicator) {
            indicator.hidden = !header;
            indicator.className = 'kw-sse-status kw-status-' + status;
            indicator.setAttribute('data-status', status);
            if (status === 'connected') {
                indicator.textContent = 'SSE: Connected';
                indicator.title = 'Real-time in-memory streaming active';
            } else if (status === 'reconnecting') {
                indicator.textContent = 'SSE: Reconnecting...';
                indicator.title = 'Connection lost, attempting reconnection';
                indicator.removeAttribute('data-sync');
                indicator.removeAttribute('data-sync-message');
            } else {
                indicator.textContent = 'SSE: Offline';
                indicator.title = 'Disconnected from streaming server';
                indicator.removeAttribute('data-sync');
                indicator.removeAttribute('data-sync-message');
            }
        }

        // Backward-compatible helper in app.js
        if (typeof w.setSseStatus === 'function') {
            w.setSseStatus(status);
        }
    }

    function resolveReconnectToken(explicitToken, initialLiveToken) {
        var live = readLiveGlobalToken();
        if (explicitToken !== undefined && explicitToken !== null) {
            if (live && live !== initialLiveToken) return undefined;
            return explicitToken;
        }
        return undefined;
    }

    function scheduleNativeReconnect(sessionZid, serverUrl, explicitToken, initialLiveToken) {
        if (reconnectTimer !== null) return;
        var delay = reconnectBackoffMs;
        reconnectBackoffMs = Math.min(reconnectBackoffMs * 2, 16000);
        reconnectTimer = setTimeout(function () {
            reconnectTimer = null;
            if (activeSessionZid === sessionZid && !activeEventSource) {
                connect(sessionZid, serverUrl, resolveReconnectToken(explicitToken, initialLiveToken), true);
            }
        }, delay);
    }

    /**
     * Connect to SSE streaming endpoint for session
     * @param {string} sessionZid
     * @param {string} [serverUrl]
     */
    function connect(sessionZid, serverUrl, token, recoverCommitted) {
        if (!sessionZid) return null;
        var initialToken = resolveEffectiveToken(token);
        if (!initialToken && typeof window.EventSource === 'undefined') return null;

        var w = (window);
        var bootstrapRoot = w.__BOOTSTRAP__ || (w.AppState && w.AppState.bootstrap) || null;
        var bootstrapSession = (bootstrapRoot && (bootstrapRoot.session_data || bootstrapRoot)) || null;
        var inLookupMode = typeof w.isLookupMode === 'function'
            ? w.isLookupMode()
            : Boolean(typeof document !== 'undefined' && document.body && document.body.getAttribute('data-view-mode') === 'lookup');
        if (bootstrapSession && bootstrapSession.server_enabled === false && inLookupMode) {
            return null;
        }
        if (!serverUrl && bootstrapSession && bootstrapSession.server_url) {
            serverUrl = bootstrapSession.server_url;
        }
        if (!serverUrl && bootstrapRoot && bootstrapRoot.server_url) {
            serverUrl = bootstrapRoot.server_url;
        }

        // Guard against file:/// filesystem URI errors
        if (window.location.protocol === 'file:' && !serverUrl) return null;

        persistedResumeState = null;

        var normalizedBase = normalizeServerBase(serverUrl, bootstrapSession);
        var effectiveToken = resolveEffectiveToken(token);

        // Reuse an existing live subscription only when session, normalized server and credential all match.
        if (activeEventSource && activeEventSource.readyState !== 2 &&
            activeSessionZid === sessionZid &&
            activeNormalizedServer === normalizedBase &&
            activeToken === effectiveToken) {
            return activeEventSource;
        }
        clearReconnectTimer();
        if (activeEventSource) {
            invalidateMembership();
            releaseSource(activeEventSource);
            activeEventSource = null;
            activeConnectionOpen = false;
            activeSessionZid = null;
            activeServerUrl = null;
            activeNormalizedServer = null;
            activeToken = '';
            activeExplicitToken = null;
            activeInitialLiveToken = '';
            activeConnectionId = 0;
            w.__sseActiveZid = null;
        }

        try {
            var sseUrl = (normalizedBase ? normalizedBase : '') + '/api/v1/events?session=' + encodeURIComponent(sessionZid);
            var initialLiveAtConnect = readLiveGlobalToken();
            var explicitAtConnect = (token !== undefined && token !== null) ? String(token) : null;
            var es = canUseSharedHub(effectiveToken)
                ? sharedAuthenticatedSource(normalizedBase, sessionZid, buildTokenResolver(token))
                : createSource(sseUrl, token);

            activeConnectionId = ++connectionCounter;
            activeEventSource = es;
            activeConnectionOpen = false;
            activeSessionZid = sessionZid;
            activeServerUrl = serverUrl || null;
            activeNormalizedServer = normalizedBase;
            activeToken = effectiveToken;
            activeExplicitToken = explicitAtConnect;
            activeInitialLiveToken = initialLiveAtConnect;
            w.__sseActiveZid = sessionZid;

            es.recoveryMode = recoverCommitted ? 'committed' : 'membership';

            updateConnectionIndicator('reconnecting');

            function notifyConnectionReady() {
                if (activeEventSource !== es) return;
                reconnectBackoffMs = 1000;
                updateConnectionIndicator('connected');
                if (!activeConnectionOpen) {
                    activeConnectionOpen = true;
                    if (typeof w.reconcileStreamMembership === 'function') {
                        w.reconcileStreamMembership({
                            session: sessionZid,
                            connectionId: activeConnectionId,
                            serverUrl: serverUrl,
                            refreshStatus: es.recoveryMode === 'committed'
                        }).catch(function(error) {
                            console.debug('[SSE] Membership recovery stopped:', error.message);
                        });
                    }
                }
            }

            es.onopen = function () {
                notifyConnectionReady();
            };

            es.onerror = function (err) {
                if (activeEventSource !== es) return;
                activeConnectionOpen = false;
                es.recoveryMode = 'committed';
                invalidateMembership();
                activeConnectionId = ++connectionCounter;
                if (es.__isAuthenticatedSource) {
                    if (err && err.isPoison) {
                        updateConnectionIndicator('error');
                    } else {
                        updateConnectionIndicator(es.readyState === 0 ? 'reconnecting' : 'disconnected');
                    }
                    return;
                }
                if (typeof es.readyState === 'number' && es.readyState !== 0) {
                    releaseSource(es);
                    activeEventSource = null;
                    updateConnectionIndicator('reconnecting');
                    scheduleNativeReconnect(sessionZid, serverUrl, explicitAtConnect, initialLiveAtConnect);
                    return;
                }
                if (es.readyState === EventSource.CONNECTING) {
                    updateConnectionIndicator('reconnecting');
                } else {
                    updateConnectionIndicator('disconnected');
                }
            };

            es.onmessage = function (e) {
                if (activeEventSource !== es) return;
                var data;
                try {
                    data = JSON.parse(e.data);
                } catch (err) {
                    console.error('[SSE] Invalid JSON event', err);
                    updateConnectionIndicator('error');
                    return;
                }
                try {
                    applyEvent(data);
                } catch (err) {
                    console.error('[SSE] Event application failed', err);
                    updateConnectionIndicator('error');
                    if (err && typeof err === 'object') err.isHandlerError = true;
                    throw err;
                }
            };
            /** @param {StreamEvent|null} data */
            function applyEvent(data) {
                if (data && (data.type === 'ping' || data.type === 'heartbeat')) return;
                if (data && data.type === 'resync_required') {
                    disconnect();
                    connect(sessionZid, serverUrl, resolveReconnectToken(explicitAtConnect, initialLiveAtConnect), true);
                    return;
                }
                if (data && data.type === 'disconnected') {
                    disconnect();
                    return;
                }
                if (!data) return;

                if (data.type === 'connected') {
                    notifyConnectionReady();
                    return;
                }

                if (data.type === 'provider_failover') {
                    if (typeof w.updateActiveProvider === 'function') {
                        var tType = data.task_type || data.task;
                        var nProv = data.new_provider || data.to || data.provider;
                        if (nProv) w.updateActiveProvider(tType, nProv);
                    }
                    return;
                }

                if (data.type === 'tag_updated') {
                    if (typeof w.applyTagUpdatedEvent === 'function') {
                        w.applyTagUpdatedEvent(data);
                        return;
                    }
                    var checkboxes = document.querySelectorAll('.kw-tag-checkbox');
                    var cb = null;
                    var hasSent = data.sentence_idx !== undefined && data.sentence_idx !== null && String(data.sentence_idx) !== '';
                    var hasTok = data.token_order !== undefined && data.token_order !== null && String(data.token_order) !== '';
                    var targetRowId = data.row_id !== undefined && data.row_id !== null ? String(data.row_id) : '';
                    for (var cIdx = 0; cIdx < checkboxes.length; cIdx++) {
                        var cand = checkboxes[cIdx];
                        if (hasTok && hasSent) {
                            if (cand.getAttribute('data-token-order') === String(data.token_order) &&
                                cand.getAttribute('data-sentence-idx') === String(data.sentence_idx)) {
                                cb = cand;
                                break;
                            }
                        } else if (targetRowId) {
                            var rowMatch = cand.getAttribute('data-row-id') === targetRowId ||
                                (!cand.hasAttribute('data-row-id') && cand.getAttribute('data-token-order') === targetRowId);
                            if (rowMatch && (!hasSent || cand.getAttribute('data-sentence-idx') === String(data.sentence_idx))) {
                                cb = cand;
                                break;
                            }
                        }
                    }
                    if (cb && cb.checked !== data.status) {
                        cb.checked = data.status;
                        var r = cb.closest ? cb.closest('tr') : cb.parentElement ? cb.parentElement.parentElement : null;
                        if (r) {
                            if (data.status) r.classList.add('kw-row-selected');
                            else r.classList.remove('kw-row-selected');
                        }
                    }
                    return;
                }

                // The canonical update command applies each event once.
                if (data.type === 'preferences_updated') {
                    if (w.receivePreferenceSnapshot) w.receivePreferenceSnapshot(data.preferences);
                    return;
                }
                if (typeof w.noteStreamMutation === 'function') w.noteStreamMutation();
                if (typeof w.receiveUpdate === 'function') {
                    w.receiveUpdate(data);
                } else if (w.AppStore) {
                    w.AppStore.applyDeltas(data);
                }
                notifyEventSubscribers(data);
            }
            return es;

        } catch (e) {
            updateConnectionIndicator('error');
            console.error('[SSE] Connection initialization failed', e);
            throw e;
        }
    }

    function reconnect(force) {
        if (!activeSessionZid) return null;
        if (activeEventSource && activeEventSource.__isAuthenticatedSource) {
            if (activeEventSource.readyState !== 1) {
                if (force || (activeEventSource.canAccelerateReconnect && activeEventSource.canAccelerateReconnect())) {
                    activeEventSource.reconnectNow(Boolean(force));
                }
            }
            return activeEventSource;
        }
        var needsReconnect = !activeEventSource || activeEventSource.readyState === 2 || reconnectTimer !== null;
        if (!needsReconnect && (!force || activeConnectionOpen)) {
            return activeEventSource;
        }
        var zid = activeSessionZid;
        var url = activeServerUrl;
        var nextToken = resolveReconnectToken(activeExplicitToken, activeInitialLiveToken);
        clearReconnectTimer();
        reconnectBackoffMs = 1000;
        if (activeEventSource) {
            releaseSource(activeEventSource);
            activeEventSource = null;
            activeConnectionOpen = false;
        }
        return connect(zid, url, nextToken, true);
    }

    /**
     * Disconnect active SSE connection
     * @param {boolean} [preserveResume]
     */
    function disconnect(preserveResume) {
        clearReconnectTimer();
        reconnectBackoffMs = 1000;
        if (!preserveResume) {
            persistedResumeState = null;
        }
        if (activeEventSource || activeSessionZid) {
            invalidateMembership();
            if (activeEventSource) {
                releaseSource(activeEventSource);
            }
            activeEventSource = null;
            activeConnectionOpen = false;
            activeSessionZid = null;
            activeServerUrl = null;
            activeNormalizedServer = null;
            activeToken = '';
            activeExplicitToken = null;
            activeInitialLiveToken = '';
            activeConnectionId = 0;
            var w = (window);
            w.__sseActiveZid = null;
            updateConnectionIndicator('disconnected');
            var indicator = document.getElementById('sse-status-indicator');
            if (indicator) {
                indicator.removeAttribute('data-sync');
                indicator.removeAttribute('data-sync-message');
            }
        }
    }

    function handlePageHide(event) {
        if (event && event.persisted) {
            if (activeSessionZid) {
                persistedResumeState = {
                    sessionZid: activeSessionZid,
                    serverUrl: activeServerUrl,
                    explicitToken: activeExplicitToken,
                    initialLiveToken: activeInitialLiveToken
                };
            }
            disconnect(true);
        } else {
            persistedResumeState = null;
            disconnect(false);
        }
    }

    function handlePageShow(event) {
        if (!event || !event.persisted || !persistedResumeState) return;
        var resume = persistedResumeState;
        persistedResumeState = null;
        var targetZid = currentDocumentZid(resume.sessionZid);
        if (!targetZid) return;
        connect(targetZid, resume.serverUrl, resolveReconnectToken(resume.explicitToken, resume.initialLiveToken), true);
    }

    var SSEBridge = {
        createSource: createSource,
        connect: connect,
        reconnect: reconnect,
        disconnect: disconnect,
        subscribe: subscribe,
        updateConnectionIndicator: updateConnectionIndicator,
        getActiveZid: function () { return activeSessionZid; },
        getActiveConnectionId: function () { return activeConnectionId; },
        getActiveSource: function () { return activeEventSource; },
        hasReconnectTimer: function () {
            return reconnectTimer !== null || Boolean(activeEventSource && activeEventSource.hasPendingReconnect && activeEventSource.hasPendingReconnect());
        },
        needsCommittedRecovery: function () { return Boolean(activeEventSource && activeEventSource.recoveryMode === 'committed'); },
        markCommittedRecoveryComplete: function (connectionId) {
            if (!activeEventSource) return;
            if (connectionId !== undefined && connectionId !== null && connectionId !== activeConnectionId) return;
            activeEventSource.recoveryMode = 'membership';
        },
        getServerUrl: function () { return activeServerUrl; },
        getMultiplexRole: function () {
            return (activeEventSource && typeof activeEventSource.getRole === 'function')
                ? activeEventSource.getRole()
                : 'direct';
        },
        getActiveStreamId: function () {
            return (activeEventSource && typeof activeEventSource.getStreamId === 'function')
                ? activeEventSource.getStreamId()
                : null;
        },
        _onPageHide: handlePageHide,
        _onPageShow: handlePageShow
    };

    var w = (typeof window !== 'undefined' ? window : null);
    if (w) {
        w.SSEBridge = SSEBridge;
        w.initSSE = connect;
        if (w.addEventListener && !w.__sseLifecycleAttached) {
            w.__sseLifecycleAttached = true;
            w.addEventListener('pagehide', function (event) {
                if (w.SSEBridge && w.SSEBridge._onPageHide) w.SSEBridge._onPageHide(event);
            });
            w.addEventListener('pageshow', function (event) {
                if (w.SSEBridge && w.SSEBridge._onPageShow) w.SSEBridge._onPageShow(event);
            });
            w.addEventListener('online', function () {
                if (w.SSEBridge && w.SSEBridge.reconnect) w.SSEBridge.reconnect(false);
            });
        }
    }

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = SSEBridge;
    }
})();
