/* Client-owned playback. Engine, browser policy and device errors stay visible. */
(function (global) {
    'use strict';
    var FETCH_TIMEOUT_MS = 75000;

    function AudioPlayback(options) {
        var current = null;
        var state = 'idle';
        var last = null;

        function publish(next, message) {
            state = next;
            options.onState({ state: next, message: message || '' });
        }

        function clearFetchTimeout(owner) {
            if (owner.timeout !== null) {
                clearTimeout(owner.timeout);
                owner.timeout = null;
            }
        }

        function disposeMedia(owner) {
            if (owner.audio) {
                owner.audio.removeEventListener('play', owner.onPlay);
                owner.audio.removeEventListener('ended', owner.onEnded);
                owner.audio.removeEventListener('error', owner.onError);
                owner.audio.pause();
                owner.audio.removeAttribute('src');
                owner.audio.load();
                owner.audio = null;
            }
            if (owner.url) {
                URL.revokeObjectURL(owner.url);
                owner.url = null;
            }
        }

        function cancel() {
            if (!current) return;
            var owner = current;
            current = null;
            clearFetchTimeout(owner);
            owner.request.abort();
            disposeMedia(owner);
            publish('cancelled');
        }

        function fail(owner, error) {
            if (current !== owner) return;
            current = null;
            clearFetchTimeout(owner);
            owner.request.abort();
            disposeMedia(owner);
            var message = error.message || 'Playback or audio device failed';
            publish('failed', message);
            options.onError(message);
        }

        function validateBlob(blob) {
            if (!blob.size || blob.size > 8 * 1024 * 1024 || !/^audio\/(wav|mpeg)$/.test(blob.type)) {
                throw new Error('Synthesis returned invalid audio');
            }
        }

        function attachMedia(owner, blob) {
            if (current !== owner) return;
            validateBlob(blob);
            owner.url = URL.createObjectURL(blob);
            var audio = new Audio();
            owner.audio = audio;
            owner.onPlay = function () {
                if (current === owner && owner.audio === audio) publish('playing');
            };
            owner.onEnded = function () {
                if (current !== owner || owner.audio !== audio) return;
                disposeMedia(owner);
                nextSegment(owner);
            };
            owner.onError = function () { mediaFailed(owner, audio, new Error('Audio decode or device failure')); };
            owner.audio.addEventListener('play', owner.onPlay);
            owner.audio.addEventListener('ended', owner.onEnded);
            owner.audio.addEventListener('error', owner.onError);
            owner.audio.src = owner.url;
            startMedia(owner, audio);
        }

        function mediaFailed(owner, audio, error) {
            if (owner.audio === audio) fail(owner, error);
        }

        function startMedia(owner, audio) {
            var playing = audio.play();
            if (playing && playing.catch) playing.catch(function (error) { mediaFailed(owner, audio, error); });
        }

        function parseErrorBody(raw, fallbackMsg) {
            if (!raw) return fallbackMsg;
            try {
                var parsed = JSON.parse(raw);
                return (parsed && parsed.message) ? parsed.message : fallbackMsg;
            } catch (e) {
                return fallbackMsg;
            }
        }

        function readErrorMessage(response, fallbackMsg) {
            if (typeof response.text === 'function') {
                return response.text().then(function (raw) {
                    throw new Error(parseErrorBody(raw, fallbackMsg));
                }, function () {
                    throw new Error(fallbackMsg);
                });
            }
            if (typeof response.json === 'function') {
                return response.json().then(function (body) {
                    throw new Error((body && body.message) || fallbackMsg);
                }, function () {
                    throw new Error(fallbackMsg);
                });
            }
            return Promise.reject(new Error(fallbackMsg));
        }

        function checkedBlob(response) {
            if (!response.ok) {
                return readErrorMessage(response, 'Audio synthesis failed (' + response.status + ')');
            }
            return response.blob();
        }

        function nextSegment(owner) {
            clearFetchTimeout(owner);
            if (owner.index === owner.segments.length) {
                current = null;
                publish('finished');
                return;
            }
            publish('loading');
            var text = owner.segments[owner.index++];
            owner.timeout = setTimeout(function () { fail(owner, new Error('Audio request timed out')); }, FETCH_TIMEOUT_MS);
            fetch(options.url(), {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-API-Token': options.token() },
                body: JSON.stringify({ text: text, language: owner.language }),
                signal: owner.request.signal
            }).then(checkedBlob).then(function (blob) {
                if (current !== owner) return;
                clearFetchTimeout(owner);
                attachMedia(owner, blob);
            }).catch(function (error) { fail(owner, error); });
        }

        function play(text, language) {
            cancel();
            last = { text: text, language: language };
            var owner = { segments: text.split('|||').map(function (part) { return part.trim(); }).filter(Boolean),
                language: language, index: 0, request: new AbortController(), audio: null, url: null, timeout: null };
            current = owner;
            nextSegment(owner);
        }

        this.play = play;
        this.cancel = cancel;
        this.retry = function () { if (last) play(last.text, last.language); };
        this.getState = function () { return state; };
    }

    function BrowserSpeechPlayback(options) {
        var current = null;
        var state = 'idle';
        var last = null;

        function emit(next, message) {
            state = next;
            options.onState({ state: next, message: message || '' });
        }

        function stopSpeech() {
            if (!current) return;
            current = null;
            if (global.speechSynthesis && global.speechSynthesis.cancel) global.speechSynthesis.cancel();
            emit('cancelled');
        }

        function failSpeech(owner, message) {
            if (current !== owner) return;
            current = null;
            emit('failed', message);
            options.onError(message);
        }

        function bindUtterance(owner, utterance) {
            utterance.onstart = function () {
                if (current === owner) emit('playing');
            };
            utterance.onend = function () {
                if (current === owner) speakNext(owner);
            };
            utterance.onerror = function (event) {
                var code = event && event.error;
                if (code === 'canceled' || code === 'interrupted') return;
                failSpeech(owner, code || 'Browser speech synthesis failed');
            };
        }

        function speakNext(owner) {
            if (owner.index === owner.segments.length) {
                owner.utterance = null;
                current = null;
                emit('finished');
                return;
            }
            emit('loading');
            var utterance = new global.SpeechSynthesisUtterance(owner.segments[owner.index++]);
            owner.utterance = utterance;
            utterance.lang = owner.language;
            bindUtterance(owner, utterance);
            global.speechSynthesis.speak(utterance);
        }

        function startSpeech(text, language) {
            stopSpeech();
            last = { text: text, language: language };
            var segments = text.split('|||').map(function (part) { return part.trim(); }).filter(Boolean);
            var owner = { segments: segments, language: language, index: 0 };
            current = owner;
            if (!global.speechSynthesis || !global.SpeechSynthesisUtterance) {
                failSpeech(owner, 'Browser speech synthesis is unavailable');
                return;
            }
            speakNext(owner);
        }

        this.play = startSpeech;
        this.cancel = stopSpeech;
        this.retry = function () { if (last) startSpeech(last.text, last.language); };
        this.getState = function () { return state; };
    }

    function isPendingTransCell(cell) {
        if (!cell) return true;
        if (cell.getAttribute('data-pending') === 'true') return true;
        if (cell.classList && cell.classList.contains('skeleton-loader')) return true;
        return Boolean(cell.querySelector && cell.querySelector('.skeleton-loader, [data-pending="true"]'));
    }

    function requireUnfinishedValidator(cell, raw) {
        if (typeof global.isUnfinishedTranslationText !== 'function') {
            throw new Error('Required canonical isUnfinishedTranslationText helper is unavailable');
        }
        return global.isUnfinishedTranslationText(cell, raw);
    }

    function isTransColCell(td, configuredTransCol) {
        var col = td.getAttribute('data-col');
        if (col === configuredTransCol || col === 'WordDestination' || col === 'word_translation') return true;
        return Boolean(td.classList && td.classList.contains('col-translation'));
    }

    function findRowTransCell(tr, configuredTransCol) {
        if (!tr) return null;
        var tds = tr.getElementsByTagName('td');
        for (var i = 0; i < tds.length; i++) {
            if (isTransColCell(tds[i], configuredTransCol)) return tds[i];
        }
        return null;
    }

    function getRowTranslationToPlay(tr, deps) {
        var cell = findRowTransCell(tr, deps.getConfiguredTransColName());
        if (isPendingTransCell(cell)) return '';
        var raw = (cell.textContent || cell.innerText || '').trim();
        if (requireUnfinishedValidator(cell, raw)) return '';
        return deps.sanitizeSpokenText(raw);
    }

    function readBootUiConfig() {
        var boot = global.AppState && global.AppState.bootstrap;
        return (boot && boot.ui_config) || {};
    }

    function toAudioFlagBool(val) {
        if (typeof global.parseAudioBoolFlag !== 'function') {
            throw new Error('Required canonical parseAudioBoolFlag helper is unavailable');
        }
        return global.parseAudioBoolFlag(val);
    }

    function effectiveRmbSource(defaultRmbSource) {
        if (typeof global.resolveAudioRmbConfig !== 'function') {
            throw new Error('Required canonical resolveAudioRmbConfig helper is unavailable');
        }
        return global.resolveAudioRmbConfig(global, false, defaultRmbSource).source;
    }

    function isRmbPlayEnabled(defaultRmbPlay) {
        if (typeof global.resolveAudioRmbConfig !== 'function') {
            throw new Error('Required canonical resolveAudioRmbConfig helper is unavailable');
        }
        return global.resolveAudioRmbConfig(global, defaultRmbPlay).enabled;
    }

    function cellTrimmedText(td) {
        return (td.textContent || td.innerText || '').trim();
    }

    function readRowLemmaAndInflected(tr, deps) {
        var tds = tr.getElementsByTagName('td');
        var lemmaCol = deps.getConfiguredLemmaColName();
        var infCol = deps.getConfiguredInflectedColName();
        var pair = { lemma: '', inflected: '' };
        for (var m = 0; m < tds.length; m++) {
            var col = tds[m].getAttribute('data-col');
            if (col === lemmaCol || col === 'WordSource') pair.lemma = cellTrimmedText(tds[m]);
            else if (col === infCol || col === 'WordSourceInflectedForm') pair.inflected = cellTrimmedText(tds[m]);
        }
        return pair;
    }

    function getRowWordsToPlay(tr, sourceMode, deps) {
        if (!tr) return '';
        if (sourceMode === 'word_translation') return getRowTranslationToPlay(tr, deps);
        var pair = readRowLemmaAndInflected(tr, deps);
        var textToPlay = (sourceMode === 'inflection' && pair.inflected) ? pair.inflected : pair.lemma;
        if (!textToPlay) textToPlay = pair.lemma || pair.inflected;
        return deps.sanitizeSpokenText(textToPlay);
    }

    function resolveRowRmbAudio(row, deps) {
        var mode = effectiveRmbSource(deps.audioRmbSource);
        if (mode === 'word_translation') {
            return { text: getRowTranslationToPlay(row, deps), lang: deps.getSessionTargetLang() };
        }
        return { text: getRowWordsToPlay(row, mode, deps), lang: deps.getSessionLang() };
    }

    function splitNonEmptyCommaParts(raw) {
        return raw.split(',').map(function (p) { return p.trim(); }).filter(function (p) { return p.length > 0; });
    }

    function getCleanConstituentInflection(rawInflection, tokenText) {
        if (!rawInflection) return '';
        var parts = splitNonEmptyCommaParts(rawInflection);
        if (parts.length <= 1) return parts.length === 1 ? parts[0] : rawInflection.trim();
        var cleanToken = (tokenText || '').trim().toLowerCase();
        var filtered = parts.filter(function (p) { return p.trim().toLowerCase() === cleanToken; });
        return filtered.length > 0 ? filtered[0] : parts[0];
    }

    function getExpandedConstituentInflection(rawInflection, tokenText) {
        var token = tokenText.trim().toLowerCase();
        var variants = rawInflection.split(',').map(function (part) { return part.trim(); });
        var constituents = variants.filter(function (part) { return Boolean(part && part.toLowerCase() !== token); });
        return constituents[0] || variants[0] || '';
    }

    function hasDelimitedCompoundChars(text) {
        return /[-_ /\\]/.test(text);
    }

    function isExactSpanRowMatch(lemmaClean, inflectedClean, spanClean) {
        if (lemmaClean === spanClean || inflectedClean === spanClean) return true;
        var parts = inflectedClean.split(',').map(function (f) { return f.trim(); });
        return parts.indexOf(spanClean) !== -1;
    }

    function isStemSpanRowMatch(lemmaClean, spanClean) {
        if (spanClean.length < 4 || lemmaClean.length < 4) return false;
        var stemLen = Math.min(spanClean.length, lemmaClean.length, 5);
        return spanClean.substring(0, stemLen) === lemmaClean.substring(0, stemLen);
    }

    function evaluateSpanRowCandidate(best, pair, spanClean) {
        var lemmaClean = pair.lemma.toLowerCase();
        var inflectedClean = pair.inflected.toLowerCase();
        if (isExactSpanRowMatch(lemmaClean, inflectedClean, spanClean)) {
            return { lemma: pair.lemma, inflected: pair.inflected, exact: true, done: true };
        }
        if (!best.exact && isStemSpanRowMatch(lemmaClean, spanClean)) {
            return { lemma: pair.lemma, inflected: pair.inflected, exact: true, done: false };
        }
        if (!best.lemma && pair.lemma) {
            return { lemma: pair.lemma, inflected: pair.inflected, exact: best.exact, done: false };
        }
        return best;
    }

    function findBestSpanRowMatch(rowIds, spanClean, deps) {
        var best = { lemma: '', inflected: '', exact: false, done: false };
        for (var j = 0; j < rowIds.length; j++) {
            var tr = deps.findTableRowById(rowIds[j]);
            if (!tr) continue;
            best = evaluateSpanRowCandidate(best, readRowLemmaAndInflected(tr, deps), spanClean);
            if (best.done) break;
        }
        return best;
    }

    function isCompoundMismatch(val, spanClean) {
        return Boolean(val) && val.toLowerCase() !== spanClean && hasDelimitedCompoundChars(val);
    }

    function resolveInflectionFromRow(best, spanClean, spanText) {
        if (!best.inflected || isCompoundMismatch(best.inflected, spanClean)) return spanText;
        var cleanInf = getCleanConstituentInflection(best.inflected, spanClean);
        if (cleanInf.toLowerCase() !== spanClean && !best.exact) return spanText;
        return cleanInf || best.lemma || spanText;
    }

    function resolveLemmaFromRow(best, spanClean, spanText) {
        var lemmaLower = best.lemma.toLowerCase();
        if (lemmaLower !== spanClean && (!best.exact || hasDelimitedCompoundChars(best.lemma))) {
            return spanText;
        }
        return best.lemma || spanText;
    }

    function readSpanTextInfo(span) {
        var spanClean = (span.getAttribute('data-lower-clean') || span.getAttribute('data-original-text') || span.textContent || '').trim().toLowerCase();
        var spanText = (span.getAttribute('data-original-text') || span.textContent || span.innerText || '').trim();
        return { clean: spanClean, text: spanText };
    }

    function getSpanSpecificSpokenWord(span, sourceMode, group, deps) {
        if (!span) return '';
        var info = readSpanTextInfo(span);
        var tokenData = deps.findTokenData(span);
        if (!tokenData || !tokenData.row_ids || tokenData.row_ids.length === 0) return info.text;
        var best = findBestSpanRowMatch(tokenData.row_ids, info.clean, deps);
        return sourceMode === 'inflection'
            ? resolveInflectionFromRow(best, info.clean, info.text)
            : resolveLemmaFromRow(best, info.clean, info.text);
    }

    function pushDistinctSpoken(words, term) {
        if (term && (words.length === 0 || words[words.length - 1] !== term)) {
            words.push(term);
        }
    }

    function pickRowSpokenTerm(pair, sourceMode, spanText) {
        var primary = (sourceMode === 'inflection' && pair.inflected) ? pair.inflected : pair.lemma;
        return primary || pair.lemma || pair.inflected || spanText;
    }

    function collectRowsSpokenTerms(rowIds, sourceMode, spanText, deps, words) {
        for (var j = 0; j < rowIds.length; j++) {
            var tr = deps.findTableRowById(rowIds[j]);
            if (!tr) continue;
            var term = pickRowSpokenTerm(readRowLemmaAndInflected(tr, deps), sourceMode, spanText);
            pushDistinctSpoken(words, deps.sanitizeSpokenText(term));
        }
    }

    function collectDirectMatchRows(rowIds, spanClean, deps) {
        var matches = [];
        for (var j = 0; j < rowIds.length; j++) {
            var tr = deps.findTableRowById(rowIds[j]);
            if (!tr) continue;
            var pair = readRowLemmaAndInflected(tr, deps);
            if (isExactSpanRowMatch(pair.lemma.toLowerCase(), pair.inflected.toLowerCase(), spanClean)) {
                matches.push({ rowId: rowIds[j], lemma: pair.lemma, inflected: pair.inflected });
            }
        }
        return matches;
    }

    function matchesExactCaseRow(r, spanText) {
        var exactParts = String(r.inflected || '').split(',').map(function (f) { return f.trim(); });
        return r.lemma === spanText || r.inflected === spanText || exactParts.indexOf(spanText) !== -1;
    }

    function narrowExactCaseRows(directMatchRows, spanText) {
        if (directMatchRows.length <= 1 || !spanText) return directMatchRows;
        var exactCaseRows = directMatchRows.filter(function (r) { return matchesExactCaseRow(r, spanText); });
        return (exactCaseRows.length > 0 && exactCaseRows.length < directMatchRows.length) ? exactCaseRows : directMatchRows;
    }

    function resolveDirectInflectionTerm(rowObj, spanClean, spanText, isMulti) {
        var resolver = isMulti ? getExpandedConstituentInflection : getCleanConstituentInflection;
        var cleanInflection = resolver(rowObj.inflected, spanClean);
        if (isCompoundMismatch(cleanInflection, spanClean)) {
            var lemmaMatches = Boolean(rowObj.lemma) && rowObj.lemma.toLowerCase() === spanClean;
            cleanInflection = lemmaMatches ? rowObj.lemma : spanText;
        }
        return cleanInflection || rowObj.lemma || spanText;
    }

    function resolveDirectMatchTerms(directMatchRows, sourceMode, spanClean, spanText, deps, words) {
        var isMulti = directMatchRows.length > 1;
        for (var d = 0; d < directMatchRows.length; d++) {
            var rowObj = directMatchRows[d];
            var raw = sourceMode === 'inflection'
                ? resolveDirectInflectionTerm(rowObj, spanClean, spanText, isMulti)
                : (rowObj.lemma || spanText);
            pushDistinctSpoken(words, deps.sanitizeSpokenText(raw));
        }
    }

    function resolveUnmatchedTokenWords(s, tokenData, sourceMode, spanText, deps, words) {
        var group = deps.findCompoundSiblingSpans(s);
        if ((!group || group.length <= 1) && tokenData.row_ids.length > 0) {
            collectRowsSpokenTerms(tokenData.row_ids, sourceMode, spanText, deps, words);
        }
        if (words.length === 0) {
            var term = deps.sanitizeSpokenText(getSpanSpecificSpokenWord(s, sourceMode, [s], deps));
            if (term) words.push(term);
        }
    }

    function hasTokenRows(tokenData) {
        return Boolean(tokenData && tokenData.row_ids && tokenData.row_ids.length > 0);
    }

    function collectSingleTokenWords(s, tokenData, info, sourceMode, deps) {
        var words = [];
        if (!hasTokenRows(tokenData)) {
            pushDistinctSpoken(words, deps.sanitizeSpokenText(info.text));
            return words;
        }
        if (s.classList && s.classList.contains('highlight-purple')) {
            collectRowsSpokenTerms(tokenData.row_ids, sourceMode, info.text, deps, words);
            return words;
        }
        var directMatchRows = narrowExactCaseRows(collectDirectMatchRows(tokenData.row_ids, info.clean, deps), info.text);
        if (directMatchRows.length > 0) {
            resolveDirectMatchTerms(directMatchRows, sourceMode, info.clean, info.text, deps, words);
        } else {
            resolveUnmatchedTokenWords(s, tokenData, sourceMode, info.text, deps, words);
        }
        return words;
    }

    function getSingleTokenWordsToPlay(s, sourceMode, chainMode, deps) {
        if (!s) return '';
        var words = collectSingleTokenWords(s, deps.findTokenData(s), readSpanTextInfo(s), sourceMode, deps);
        var delim = (chainMode === 'separate' || chainMode === 'per_word') ? ' ||| ' : ' ';
        return words.join(delim);
    }

    function getCompoundWordsToPlay(targetSpan, sourceMode, deps) {
        if (!targetSpan) return '';
        var group = deps.findCompoundSiblingSpans(targetSpan);
        if (!group || group.length === 0) group = [targetSpan];
        var words = [];
        for (var i = 0; i < group.length; i++) {
            var term = getSingleTokenWordsToPlay(group[i], sourceMode, undefined, deps);
            if (term) words.push(term);
        }
        return words.join(' ');
    }

    global.DeskAudioResolver = {
        isPendingTransCell: isPendingTransCell,
        isTransColCell: isTransColCell,
        findRowTransCell: findRowTransCell,
        getRowTranslationToPlay: getRowTranslationToPlay,
        readBootUiConfig: readBootUiConfig,
        toAudioFlagBool: toAudioFlagBool,
        effectiveRmbSource: effectiveRmbSource,
        isRmbPlayEnabled: isRmbPlayEnabled,
        getRowWordsToPlay: getRowWordsToPlay,
        resolveRowRmbAudio: resolveRowRmbAudio,
        getCleanConstituentInflection: getCleanConstituentInflection,
        getExpandedConstituentInflection: getExpandedConstituentInflection,
        getSpanSpecificSpokenWord: getSpanSpecificSpokenWord,
        getSingleTokenWordsToPlay: getSingleTokenWordsToPlay,
        getCompoundWordsToPlay: getCompoundWordsToPlay
    };

    global.DeskAudioPlayback = AudioPlayback;
    global.DeskBrowserSpeechPlayback = BrowserSpeechPlayback;
}(window));
