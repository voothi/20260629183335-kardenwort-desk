/**
 * @file translation-validation.js
 * Canonical stored translation failure and unfinished-translation classifiers
 * mirroring kardenwort_translation_validation.py without broad substring matching.
 */
(function () {
    'use strict';

    var EXACT_HTTP_429_RE = /^HTTP\s+429\s+Too\s+Many\s+Requests$/i;
    var PROVIDER_HTTP_429_RE = /^Error\s+calling\s+[^\r\n]*\bHTTP\s+429\b[^\r\n]*$/i;
    var LEGACY_SKELETON_LABELS = {
        '...': true,
        'loading...': true,
        'translating...': true,
        'loading translation...': true,
        'retrying...': true,
        'google...': true,
        'deepl...': true,
        'argos...': true,
        'intellifiller...': true
    };
    var _FALSE_BOOL_STRINGS = { '': true, 'false': true, '0': true, 'no': true, 'off': true };
    var _TRUE_BOOL_STRINGS = { 'true': true, '1': true, 'yes': true, 'on': true };

    /** @param {unknown} value @returns {boolean} */
    function isStoredRateLimitFailure(value) {
        if (typeof value !== 'string') return false;
        var text = value.trim();
        if (!text) return false;
        return EXACT_HTTP_429_RE.test(text) || PROVIDER_HTTP_429_RE.test(text);
    }

    /** @param {unknown} value @returns {boolean} */
    function isStoredTranslationFailure(value) {
        if (typeof value !== 'string') return false;
        var text = value.trim();
        if (!text) return false;
        if (
            text.indexOf('[FAILED]') === 0 ||
            text.indexOf('[Error') === 0 ||
            text.indexOf('[Translation Error') === 0
        ) {
            return true;
        }
        return isStoredRateLimitFailure(text);
    }

    /** @param {unknown} value @returns {boolean} */
    function isUnfinishedTranslationValue(value) {
        if (value === null || value === undefined) return true;
        var text = String(value).trim();
        if (!text || text.indexOf('skeleton-loader') !== -1 || text.indexOf('data-pending') !== -1) {
            return true;
        }
        return isStoredTranslationFailure(text);
    }

    function hasNonEmptyProvenanceAttr(node) {
        if (!node || typeof node.getAttribute !== 'function') return false;
        var val = node.getAttribute('data-provenance');
        return typeof val === 'string' && val.trim().length > 0;
    }

    function childHasProvenance(cell) {
        if (typeof cell.querySelectorAll === 'function') {
            var nodes = cell.querySelectorAll('[data-provenance]');
            for (var i = 0; i < nodes.length; i++) {
                if (hasNonEmptyProvenanceAttr(nodes[i])) return true;
            }
            return false;
        }
        return Boolean(cell.querySelector && hasNonEmptyProvenanceAttr(cell.querySelector('[data-provenance]')));
    }

    function cellHasProvenance(cell) {
        if (!cell) return false;
        return hasNonEmptyProvenanceAttr(cell) || childHasProvenance(cell);
    }

    function hasPendingAttr(el) {
        return Boolean(
            el.getAttribute &&
            (el.getAttribute('data-pending') === 'true' ||
                el.getAttribute('data-skeleton-placeholder') === 'true')
        );
    }

    function cellHasPendingSkeleton(cell) {
        if (!cell) return false;
        if (hasPendingAttr(cell) || hasSkeletonClass(cell)) return true;
        return Boolean(
            cell.querySelector &&
            cell.querySelector('.skeleton-loader, .kw-skeleton-cell, [data-pending="true"], [data-skeleton-placeholder="true"]')
        );
    }

    /** @param {Element|string|null|undefined} cell @param {string=} raw @returns {boolean} */
    function isUnfinishedTranslationText(cell, raw) {
        if (arguments.length === 1) {
            return isUnfinishedTranslationValue(cell);
        }
        if (cellHasPendingSkeleton(cell)) return true;
        if (typeof raw !== 'string' || isUnfinishedTranslationValue(raw)) return true;
        var norm = raw.trim().toLowerCase();
        if (!hasOwn(LEGACY_SKELETON_LABELS, norm)) return false;
        return !cellHasProvenance(cell);
    }

    function parseAudioBoolFlag(val) {
        if (typeof val === 'boolean') return val;
        if (typeof val === 'number') return val !== 0;
        if (typeof val !== 'string') return false;
        var norm = val.trim().toLowerCase();
        if (hasOwn(_FALSE_BOOL_STRINGS, norm)) return false;
        return hasOwn(_TRUE_BOOL_STRINGS, norm);
    }

    function readBootUiScope(w) {
        var boot = w && w.AppState ? w.AppState.bootstrap : null;
        return boot ? boot.ui_config : null;
    }

    function readAudioRmbScopes(w) {
        var cfg = w ? w.__CONFIG__ : null;
        return [cfg, cfg ? cfg.ui_config : null, readBootUiScope(w)];
    }

    function readRawAudioRmbPlay(w) {
        var scopes = readAudioRmbScopes(w);
        for (var i = 0; i < scopes.length; i++) {
            if (scopes[i] && scopes[i].audio_rmb_play !== undefined) return scopes[i].audio_rmb_play;
        }
        return undefined;
    }

    function readRawAudioRmbSource(w) {
        var scopes = readAudioRmbScopes(w);
        for (var i = 0; i < scopes.length; i++) {
            if (scopes[i] && scopes[i].audio_rmb_source) return scopes[i].audio_rmb_source;
        }
        return undefined;
    }

    function resolveAudioRmbConfig(w, defaultPlay, defaultSource) {
        var target = w || (typeof window !== 'undefined' ? window : null);
        var rawPlay = readRawAudioRmbPlay(target);
        var rawSource = readRawAudioRmbSource(target);
        var enabled = rawPlay !== undefined ? parseAudioBoolFlag(rawPlay) : Boolean(defaultPlay);
        var source = String(rawSource || defaultSource || 'word_translation').trim().toLowerCase();
        return { enabled: enabled, source: source };
    }

    function hasOwn(obj, key) {
        return Object.prototype.hasOwnProperty.call(obj, key);
    }

    function hasNonEmptyId(val) {
        return val !== undefined && val !== null && String(val) !== '';
    }

    function positiveSentenceKey(obj) {
        if (!obj || obj.sentence_idx === undefined || obj.sentence_idx === null) return null;
        return Number(obj.sentence_idx) > 0 ? String(obj.sentence_idx) : null;
    }

    function indexAppRowCoords(idx, rk, cand, cKey) {
        if (!hasOwn(idx.byCoord, cKey)) idx.byCoord[cKey] = [];
        idx.byCoord[cKey].push(cand);
        idx.byComposite[cKey + ':' + String(rk)] = cand;
        if (hasNonEmptyId(cand.row_id)) {
            idx.byComposite[cKey + ':' + String(cand.row_id)] = cand;
        }
    }

    function indexAppRowProvenance(idx, rk, cand, cKey, tKey) {
        if (cKey) {
            idx.byProvComposite[cKey + ':' + String(rk)] = cand.provenance;
            if (hasNonEmptyId(cand.row_id)) idx.byProvComposite[cKey + ':' + String(cand.row_id)] = cand.provenance;
            if (!hasOwn(idx.byProvCoord, cKey)) idx.byProvCoord[cKey] = cand.provenance;
        } else if (!hasOwn(idx.byProvNoSentTok, tKey)) {
            idx.byProvNoSentTok[tKey] = cand.provenance;
        }
        if (!hasOwn(idx.byProvTok, tKey)) idx.byProvTok[tKey] = cand.provenance;
    }

    function getAppStateRows() {
        return (typeof window !== 'undefined' && window.AppState && window.AppState.rows) ? window.AppState.rows : null;
    }

    function indexAppRowEntry(idx, rk, cand) {
        if (!cand || cand.token_order === undefined || cand.token_order === null) return;
        var tKey = String(cand.token_order);
        var sKey = positiveSentenceKey(cand);
        var cKey = sKey ? (sKey + ':' + tKey) : null;
        if (cKey) indexAppRowCoords(idx, rk, cand, cKey);
        if (cand.provenance) indexAppRowProvenance(idx, rk, cand, cKey, tKey);
    }

    function buildAppRowsCoordIndex() {
        var idx = { byCoord: {}, byComposite: {}, byProvCoord: {}, byProvComposite: {}, byProvNoSentTok: {}, byProvTok: {} };
        var rows = getAppStateRows();
        if (!rows) return idx;
        for (var rk in rows) {
            indexAppRowEntry(idx, rk, rows[rk]);
        }
        return idx;
    }

    function lookupCompositeProvenance(idx, cKey, rowId) {
        if (!hasNonEmptyId(rowId)) return undefined;
        var compKey = cKey + ':' + String(rowId);
        return hasOwn(idx.byProvComposite, compKey) ? idx.byProvComposite[compKey] : undefined;
    }

    function hasSingleCoordProv(idx, coordRows, cKey) {
        return Boolean(coordRows && coordRows.length === 1 && hasOwn(idx.byProvCoord, cKey));
    }

    function hasNoCoordProv(idx, coordRows, tKey) {
        return (!coordRows || coordRows.length === 0) && hasOwn(idx.byProvNoSentTok, tKey);
    }

    function findSentencedProvenanceFallback(idx, rowData, targetSent, tKey) {
        var cKey = targetSent + ':' + tKey;
        var compHit = lookupCompositeProvenance(idx, cKey, rowData.row_id);
        if (compHit !== undefined) return compHit;
        var coordRows = idx.byCoord[cKey];
        if (hasSingleCoordProv(idx, coordRows, cKey)) return idx.byProvCoord[cKey];
        return hasNoCoordProv(idx, coordRows, tKey) ? idx.byProvNoSentTok[tKey] : undefined;
    }

    function hasTokenOrder(rowData) {
        return Boolean(rowData) && rowData.token_order !== undefined && rowData.token_order !== null;
    }

    function findRowProvenanceFallback(rowData, appRowsIndex) {
        if (!hasTokenOrder(rowData) || !getAppStateRows()) return undefined;
        var idx = appRowsIndex || buildAppRowsCoordIndex();
        var tKey = String(rowData.token_order);
        var targetSent = positiveSentenceKey(rowData);
        if (targetSent) return findSentencedProvenanceFallback(idx, rowData, targetSent, tKey);
        return hasOwn(idx.byProvTok, tKey) ? idx.byProvTok[tKey] : undefined;
    }

    function sameNormLemma(a, b) {
        return String(a).trim().toLowerCase() === String(b).trim().toLowerCase();
    }

    function candidateRowIdMatches(onlyCand, rIdStr) {
        if (!rIdStr || onlyCand.row_id === undefined || onlyCand.row_id === null) return true;
        return String(onlyCand.row_id) === rIdStr;
    }

    function candidateLemmaCompatible(cand, word) {
        if (!word || !word.lemma || !cand.lemma) return true;
        return sameNormLemma(cand.lemma, word.lemma);
    }

    function matchSingleCoordCandidate(onlyCand, word, rIdStr) {
        if (candidateRowIdMatches(onlyCand, rIdStr)) return onlyCand;
        return candidateLemmaCompatible(onlyCand, word) ? onlyCand : null;
    }

    function matchMultiCoordByLemma(coordList, word) {
        if (!word || !word.lemma) return null;
        var wLemNorm = String(word.lemma).trim().toLowerCase();
        var lemMatches = coordList.filter(function (cand) {
            return Boolean(cand.lemma && String(cand.lemma).trim().toLowerCase() === wLemNorm);
        });
        return lemMatches.length === 1 ? lemMatches[0] : null;
    }

    function findDirectSentencedRow(rIdStr, wSent) {
        if (!rIdStr) return null;
        var row = window.AppState.rows[rIdStr];
        if (!row) return null;
        return (!Number(row.sentence_idx) || String(row.sentence_idx) === wSent) ? row : null;
    }

    function lookupCompositeRow(idx, cKey, rIdStr) {
        if (!rIdStr) return null;
        var key = cKey + ':' + rIdStr;
        return hasOwn(idx.byComposite, key) ? idx.byComposite[key] : null;
    }

    function resolveSentencedCardAppRow(word, rIdStr, tOrdStr, wSent, appRowsIndex) {
        var idx = appRowsIndex || buildAppRowsCoordIndex();
        var cKey = wSent + ':' + tOrdStr;
        var hit = lookupCompositeRow(idx, cKey, rIdStr) || findDirectSentencedRow(rIdStr, wSent);
        if (hit) return hit;
        var coordList = idx.byCoord[cKey] || [];
        if (coordList.length === 1) return matchSingleCoordCandidate(coordList[0], word, rIdStr);
        return coordList.length > 1 ? matchMultiCoordByLemma(coordList, word) : null;
    }

    function isSentenceMismatch(row, wSent) {
        return Boolean(wSent) && Number(row.sentence_idx) > 0 && String(row.sentence_idx) !== wSent;
    }

    function lookupTokenRowForWord(tOrdStr, word) {
        var byTok = window.AppState.rows[tOrdStr];
        return (byTok && candidateLemmaCompatible(byTok, word)) ? byTok : null;
    }

    function resolveFallbackCardAppRow(word, rIdStr, tOrdStr, wSent) {
        var byId = rIdStr ? window.AppState.rows[rIdStr] : null;
        if (byId) return isSentenceMismatch(byId, wSent) ? null : byId;
        if (wSent || !tOrdStr) return null;
        return lookupTokenRowForWord(tOrdStr, word);
    }

    function resolveCardAppRow(word, rIdStr, tOrdStr, appRowsIndex) {
        if (!getAppStateRows()) return null;
        var wSent = positiveSentenceKey(word);
        if (wSent && tOrdStr) {
            var hit = resolveSentencedCardAppRow(word, rIdStr, tOrdStr, wSent, appRowsIndex);
            if (hit) return hit;
        }
        return resolveFallbackCardAppRow(word, rIdStr, tOrdStr, wSent);
    }

    function isStatusFinishedObj(st) {
        if (!st) return false;
        if (typeof st === 'object') return st.isFinished === true;
        return st === 'finished';
    }

    function isAppStateFinished() {
        var st = (typeof window !== 'undefined') ? window.AppState : null;
        if (!st) return false;
        return st.isFinished === true || st.stage === 'finished' || isStatusFinishedObj(st.status);
    }

    function isAppStateFailed() {
        var st = (typeof window !== 'undefined') ? window.AppState : null;
        return Boolean(st && (st.textTranslationFailed || st.textTranslationStatus === 'failed'));
    }

    function isWatchdogResolved() {
        return typeof window !== 'undefined' && window._kwWatchdogResolved === true;
    }

    function isFailureScanSuppressed(isFinished, isFailed) {
        return Boolean(isFinished || isFailed || isWatchdogResolved());
    }

    function tdHasStoredFailure(td) {
        if (cellHasPendingSkeleton(td)) return false;
        var raw = (td.textContent || td.innerText || '').trim();
        return Boolean(raw && isStoredTranslationFailure(raw));
    }

    function countDomTranslationFailures(isFinished, isFailed) {
        if (isFailureScanSuppressed(isFinished, isFailed) || typeof document === 'undefined') return 0;
        var failCount = 0;
        var selector = '#lemma-table tbody td.col-translation, ' +
            '#lemma-table tbody td[data-col="WordDestination"], ' +
            '#lemma-table tbody td[data-col="word_translation"]';
        var tds = document.querySelectorAll(selector);
        for (var i = 0; i < tds.length; i++) {
            if (tdHasStoredFailure(tds[i])) failCount += 1;
        }
        return failCount;
    }

    function resolveActiveTabSeqFromDom() {
        var activeChip = document.querySelector('.kw-tab-chip.active');
        if (!activeChip) return null;
        var parsed = parseInt(String(activeChip.getAttribute('data-tab-seq')), 10);
        return isNaN(parsed) ? null : parsed;
    }

    function resolveActiveTabSeqFromTabs() {
        if (!window.WorkspaceTabs || typeof window.WorkspaceTabs.getActiveTabSeq !== 'function') return null;
        var seq = window.WorkspaceTabs.getActiveTabSeq();
        return (seq !== null && seq !== undefined) ? seq : null;
    }

    function resolveActiveTabSeq(cards) {
        var tabSeq = resolveActiveTabSeqFromTabs();
        if (tabSeq !== null) return tabSeq;
        if (window._kwActiveTabSeq !== undefined && window._kwActiveTabSeq !== null) return window._kwActiveTabSeq;
        var domSeq = resolveActiveTabSeqFromDom();
        if (domSeq !== null) return domSeq;
        if (cards.length === 0) return null;
        return cards[0].seq_num !== undefined ? cards[0].seq_num : 1;
    }

    function hasSkeletonMarkup(val) {
        if (!val) return false;
        var s = String(val);
        return s.indexOf('skeleton-loader') !== -1 || s.indexOf('data-pending') !== -1;
    }

    function hasWordPendingFlag(word) {
        return Boolean(word.is_pending || word.is_ipa_pending || word.is_morph_pending);
    }

    function isCardWordPending(word, isFinished, isFailed) {
        if (hasWordPendingFlag(word)) return true;
        if (hasSkeletonMarkup(word.translation) || hasSkeletonMarkup(word.row_html)) return true;
        return !isFailureScanSuppressed(isFinished, isFailed) && isStoredTranslationFailure(word.translation);
    }

    function isCardTextStillPending(card, isFinished, isFailed) {
        if (isFinished || isFailed || window._kwWatchdogResolved) return false;
        return card.sentence_idx > 0 && isUnfinishedTranslationValue(card.translated_text);
    }

    function countInactiveCardPending(card, isFinished, isFailed) {
        var count = 0;
        var words = card.words || [];
        for (var wIdx = 0; wIdx < words.length; wIdx++) {
            if (isCardWordPending(words[wIdx], isFinished, isFailed)) count += 1;
        }
        if (isCardTextStillPending(card, isFinished, isFailed)) count += 1;
        return count;
    }

    function countActiveCardPending(card, isFinished, isFailed, tcHasSkel, tcHasFailure) {
        if (isFinished || isFailed || window._kwWatchdogResolved || tcHasSkel) return 0;
        return (isCardTextStillPending(card, false, false) || tcHasFailure) ? 1 : 0;
    }

    function translationContainerHasSkel(tc) {
        if (tc.classList.contains('skeleton-loader') || tc.getAttribute('data-pending') === 'true') return true;
        return Boolean(tc.querySelector('.skeleton-loader, [data-pending="true"]'));
    }

    function inspectTranslationContainerPending(isFinished, isFailed) {
        var tc = document.getElementById('translation-container');
        if (!tc) return { hasSkel: false, hasFailure: false };
        var hasSkel = translationContainerHasSkel(tc);
        var tcText = (tc.textContent || tc.innerText || '').trim();
        var hasFailure = !hasSkel && !isFailureScanSuppressed(isFinished, isFailed) && isStoredTranslationFailure(tcText);
        return { hasSkel: hasSkel, hasFailure: hasFailure };
    }

    function countCardListPending(cards, isFinished, isFailed, tcState) {
        var count = 0;
        var activeSeq = resolveActiveTabSeq(cards);
        for (var i = 0; i < cards.length; i++) {
            var isActive = activeSeq !== null && cards[i].seq_num === activeSeq;
            count += isActive
                ? countActiveCardPending(cards[i], isFinished, isFailed, tcState.hasSkel, tcState.hasFailure)
                : countInactiveCardPending(cards[i], isFinished, isFailed);
        }
        return count;
    }

    function countPendingSkeletons(getCardsFn) {
        var domCount = document.querySelectorAll('.skeleton-loader, [data-pending="true"]').length;
        var isFinished = isAppStateFinished();
        var isFailed = isAppStateFailed();
        var baseCount = domCount + countDomTranslationFailures(isFinished, isFailed);
        var tcState = inspectTranslationContainerPending(isFinished, isFailed);
        var cards = typeof getCardsFn === 'function' ? getCardsFn() : [];
        if (!cards || cards.length === 0) return baseCount + (tcState.hasFailure ? 1 : 0);
        return baseCount + countCardListPending(cards, isFinished, isFailed, tcState);
    }

    function wordHasAnySkeleton(word) {
        if (word.is_pending || word.is_ipa_pending || word.is_morph_pending) return true;
        return hasSkeletonMarkup(word.translation) || hasSkeletonMarkup(word.ipa) ||
            hasSkeletonMarkup(word.morphology) || hasSkeletonMarkup(word.row_html);
    }

    function clearWordPendingFlags(word) {
        word.is_pending = false;
        word.pending_provider = null;
        word.is_ipa_pending = false;
        word.is_morph_pending = false;
        word.enrich_pending_provider = null;
        word.row_html = null;
    }

    function resolveAppRowTrans(appRow) {
        if (!appRow) return '';
        if (appRow.trans !== undefined && appRow.trans !== '') return appRow.trans;
        if (appRow.WordDestination !== undefined && appRow.WordDestination !== '') return appRow.WordDestination;
        return appRow.word_translation || '';
    }

    function resolveAppRowMorph(appRow) {
        if (!appRow) return '';
        if (appRow.morphology !== undefined && appRow.morphology !== '') return appRow.morphology;
        if (appRow.morph !== undefined && appRow.morph !== '') return appRow.morph;
        return appRow.WordSourceMorphologyAI || '';
    }

    function applyDefinedField(target, targetKey, primaryVal, fallbackVal) {
        if (primaryVal !== undefined) target[targetKey] = primaryVal;
        else if (fallbackVal !== undefined) target[targetKey] = fallbackVal;
    }

    function applyAppRowMetaToWord(word, appRow) {
        if (!appRow) return;
        if (appRow.lemma) word.lemma = appRow.lemma;
        applyDefinedField(word, 'pos', appRow.pos, appRow.WordSourcePOS);
        applyDefinedField(word, 'gender', appRow.gender, appRow.WordSourceGender);
        if (appRow.provenance) word.provenance = appRow.provenance;
    }

    function applyAppRowTransToWord(word, appRow, hasTransSkel) {
        var resolvedTrans = resolveAppRowTrans(appRow);
        if (resolvedTrans && !isUnfinishedTranslationValue(resolvedTrans)) word.translation = resolvedTrans;
        else if (hasTransSkel || isStoredTranslationFailure(word.translation)) word.translation = '';
    }

    function applyAppRowTextFieldsToWord(word, appRow, flags) {
        applyAppRowTransToWord(word, appRow, flags.trans);
        if (appRow && appRow.ipa) word.ipa = appRow.ipa;
        else if (flags.ipa) word.ipa = '';
    }

    function applyAppRowMorphToWord(word, appRow, hasMorphSkel) {
        var updatedMorph = resolveAppRowMorph(appRow);
        if (updatedMorph) word.morphology = updatedMorph;
        else if (hasMorphSkel) word.morphology = '';
    }

    function wordNeedsSkeletonNormalization(word) {
        return wordHasAnySkeleton(word) || isStoredTranslationFailure(word.translation);
    }

    function normalizeCardWordSkeleton(word, appRowsIndex) {
        if (!wordNeedsSkeletonNormalization(word)) return;
        var flags = {
            trans: hasSkeletonMarkup(word.translation),
            ipa: hasSkeletonMarkup(word.ipa),
            morph: hasSkeletonMarkup(word.morphology)
        };
        clearWordPendingFlags(word);
        var rIdStr = hasNonEmptyId(word.row_id) ? String(word.row_id) : '';
        var tOrdStr = (word.token_order !== undefined && word.token_order !== null) ? String(word.token_order) : rIdStr;
        var appRow = resolveCardAppRow(word, rIdStr, tOrdStr, appRowsIndex);
        applyAppRowTextFieldsToWord(word, appRow, flags);
        applyAppRowMorphToWord(word, appRow, flags.morph);
        applyAppRowMetaToWord(word, appRow);
    }

    function normalizeCardModelSkeletons(card, appRowsIndex) {
        var words = card.words || [];
        for (var wIdx = 0; wIdx < words.length; wIdx++) {
            normalizeCardWordSkeleton(words[wIdx], appRowsIndex);
        }
        if (card.translated_text && (hasSkeletonMarkup(card.translated_text) || isStoredTranslationFailure(card.translated_text))) {
            card.translated_text = '';
        }
    }

    function rebindWorkspaceTabsAfterNormalize() {
        var tabs = window.WorkspaceTabs;
        if (!tabs) return;
        if (typeof tabs.rebindActiveTab === 'function') tabs.rebindActiveTab();
        if (typeof tabs.updateActiveTabTranslation === 'function') tabs.updateActiveTabTranslation();
    }

    function normalizeCardSkeletons(mode, getCardsFn) {
        var cards = typeof getCardsFn === 'function' ? getCardsFn() : [];
        if (cards && cards.length > 0) {
            var appRowsIndex = buildAppRowsCoordIndex();
            for (var c = 0; c < cards.length; c++) {
                normalizeCardModelSkeletons(cards[c], appRowsIndex);
            }
        }
        rebindWorkspaceTabsAfterNormalize();
    }

    function parsePositiveSecondsMs(rawVal) {
        if (rawVal == null || typeof rawVal === 'boolean') return null;
        var str = String(rawVal).trim();
        if (!str) return null;
        var n = Number(str);
        return (isFinite(n) && n > 0) ? Math.round(n * 1000) : null;
    }

    function extractTimeoutMsFromObject(obj) {
        if (!obj || typeof obj !== 'object') return null;
        var topMs = parsePositiveSecondsMs(obj.progressive_timeout_seconds);
        if (topMs) return topMs;
        return obj.ui_config ? parsePositiveSecondsMs(obj.ui_config.progressive_timeout_seconds) : null;
    }

    function throwMalformedBootstrapJson(err) {
        console.error('[Bootstrap] Error parsing #kardenwort-bootstrap JSON:', err);
        var msg = (err && err.message) ? err.message : String(err);
        throw new Error('Malformed #kardenwort-bootstrap JSON: ' + msg);
    }

    function parseBootstrapJson(raw) {
        try {
            return JSON.parse(raw);
        } catch (err) {
            throwMalformedBootstrapJson(err);
        }
    }

    function readBootstrapDomTimeoutMs() {
        var bootEl = document.getElementById('kardenwort-bootstrap');
        var raw = bootEl ? (bootEl.textContent || '').trim() : '';
        if (!raw || raw === '{}') return null;
        return extractTimeoutMsFromObject(parseBootstrapJson(raw));
    }

    function readBootstrapTimeoutMs() {
        var cfgMs = window.__CONFIG__ ? parsePositiveSecondsMs(window.__CONFIG__.progressive_timeout_seconds) : null;
        if (cfgMs) return cfgMs;
        var bootMs = (window.AppState && window.AppState.bootstrap) ? extractTimeoutMsFromObject(window.AppState.bootstrap) : null;
        return bootMs || readBootstrapDomTimeoutMs();
    }

    function isTableCellOrScrollWrapper(el) {
        if (!el) return false;
        var tagName = el.tagName ? String(el.tagName).toUpperCase() : '';
        if (tagName === 'TD' || tagName === 'TH') return true;
        return Boolean(el.classList && el.classList.contains('scrollable-cell'));
    }

    function clearEmptyCellSkeletonMeta(cellTarget, scrollTarget) {
        if (scrollTarget && !(scrollTarget.textContent || '').trim()) {
            scrollTarget.removeAttribute('title');
            scrollTarget.removeAttribute('data-provenance');
        }
        if (cellTarget && !(cellTarget.textContent || '').trim()) {
            cellTarget.removeAttribute('title');
            cellTarget.removeAttribute('data-provenance');
            cellTarget.removeAttribute('data-orig-html');
            cellTarget.removeAttribute('data-orig-title');
        }
    }

    function isSkeletonPlaceholderNode(el, hadSkeletonClass) {
        if (!el) return false;
        if (el.getAttribute && el.getAttribute('data-skeleton-placeholder') === 'true') return true;
        var cleaned = String(el.textContent || '').trim();
        if (!cleaned) return true;
        return Boolean(hadSkeletonClass && hasOwn(LEGACY_SKELETON_LABELS, cleaned.toLowerCase()));
    }

    function removeSkeletonClassesAndAttrs(el) {
        el.classList.remove('skeleton-loader');
        el.classList.remove('kw-skeleton-cell');
        el.removeAttribute('data-pending');
        el.removeAttribute('data-skeleton-placeholder');
    }

    function hasSkeletonClass(el) {
        return Boolean(el.classList && (el.classList.contains('skeleton-loader') || el.classList.contains('kw-skeleton-cell')));
    }

    function stripSingleNestedSkeletonNode(child, container) {
        if (child === container) return;
        var childIsPlaceholder = isSkeletonPlaceholderNode(child, hasSkeletonClass(child));
        removeSkeletonClassesAndAttrs(child);
        if (!isTableCellOrScrollWrapper(child) && child.parentNode && childIsPlaceholder) {
            child.parentNode.removeChild(child);
        }
    }

    function stripNestedSkeletonNodes(container) {
        if (!container || !container.querySelectorAll) return;
        var nested = container.querySelectorAll('.skeleton-loader, .kw-skeleton-cell, [data-pending="true"], [data-skeleton-placeholder="true"]');
        for (var n = 0; n < nested.length; n++) {
            stripSingleNestedSkeletonNode(nested[n], container);
        }
    }

    function stripTextContainerSkeleton(el, isPlaceholder) {
        stripNestedSkeletonNodes(el);
        if (!isPlaceholder) return;
        el.removeAttribute('title');
        if (!el.querySelector('span.word')) el.textContent = '';
    }

    function resolveTableCellTarget(el) {
        var tag = el.tagName ? String(el.tagName).toUpperCase() : '';
        if (tag === 'TD' || tag === 'TH') return el;
        return el.closest ? el.closest('td, th') : null;
    }

    function resolveScrollTarget(el) {
        if (el.classList && el.classList.contains('scrollable-cell')) return el;
        return el.querySelector ? el.querySelector('.scrollable-cell') : null;
    }

    function stripTableCellSkeleton(el, isPlaceholder) {
        stripNestedSkeletonNodes(el);
        if (!el.children.length && isPlaceholder) el.textContent = '';
        clearEmptyCellSkeletonMeta(resolveTableCellTarget(el), resolveScrollTarget(el));
    }

    function stripLeafSkeletonNode(el, isPlaceholder) {
        var parentTd = el.closest ? el.closest('td') : null;
        var parentScroll = (el.parentNode && el.parentNode.classList && el.parentNode.classList.contains('scrollable-cell')) ? el.parentNode : null;
        if (isPlaceholder) {
            el.removeAttribute('title');
            el.textContent = '';
            if (el.parentNode) el.parentNode.removeChild(el);
        }
        clearEmptyCellSkeletonMeta(parentTd, parentScroll);
    }

    function stripSkeletonPlaceholderNode(el) {
        if (!el) return;
        var isPlaceholder = isSkeletonPlaceholderNode(el, hasSkeletonClass(el));
        removeSkeletonClassesAndAttrs(el);
        if (el.id === 'translation-container' || el.id === 'source-container') {
            stripTextContainerSkeleton(el, isPlaceholder);
            return;
        }
        if (isTableCellOrScrollWrapper(el)) {
            stripTableCellSkeleton(el, isPlaceholder);
            return;
        }
        stripLeafSkeletonNode(el, isPlaceholder);
    }

    var SkeletonLifecycle = {
        buildAppRowsCoordIndex: buildAppRowsCoordIndex,
        findRowProvenanceFallback: findRowProvenanceFallback,
        resolveCardAppRow: resolveCardAppRow,
        countDomTranslationFailures: countDomTranslationFailures,
        countPendingSkeletons: countPendingSkeletons,
        hasSkeletonMarkup: hasSkeletonMarkup,
        normalizeCardWordSkeleton: normalizeCardWordSkeleton,
        normalizeCardSkeletons: normalizeCardSkeletons,
        parsePositiveSecondsMs: parsePositiveSecondsMs,
        extractTimeoutMsFromObject: extractTimeoutMsFromObject,
        readBootstrapTimeoutMs: readBootstrapTimeoutMs,
        isTableCellOrScrollWrapper: isTableCellOrScrollWrapper,
        clearEmptyCellSkeletonMeta: clearEmptyCellSkeletonMeta,
        isSkeletonPlaceholderNode: isSkeletonPlaceholderNode,
        stripNestedSkeletonNodes: stripNestedSkeletonNodes,
        stripSkeletonPlaceholderNode: stripSkeletonPlaceholderNode
    };

    var api = {
        isStoredRateLimitFailure: isStoredRateLimitFailure,
        isStoredTranslationFailure: isStoredTranslationFailure,
        isUnfinishedTranslationValue: isUnfinishedTranslationValue,
        isUnfinishedTranslationText: isUnfinishedTranslationText,
        parseAudioBoolFlag: parseAudioBoolFlag,
        resolveAudioRmbConfig: resolveAudioRmbConfig,
        SkeletonLifecycle: SkeletonLifecycle
    };

    var w = (typeof window !== 'undefined' ? window : null);
    if (w) {
        w.TranslationValidation = api;
        w.SkeletonLifecycle = SkeletonLifecycle;
        w.isStoredRateLimitFailure = isStoredRateLimitFailure;
        w.isStoredTranslationFailure = isStoredTranslationFailure;
        w.isUnfinishedTranslationValue = isUnfinishedTranslationValue;
        w.isUnfinishedTranslationText = isUnfinishedTranslationText;
        w.parseAudioBoolFlag = parseAudioBoolFlag;
        w.resolveAudioRmbConfig = resolveAudioRmbConfig;
        w.stripSkeletonPlaceholderNode = stripSkeletonPlaceholderNode;
    }

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;
    }
})();
