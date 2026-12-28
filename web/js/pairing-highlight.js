/**
 * @file pairing-highlight.js
 * Modular multi-word pairing solver and bidirectional highlight synchronization (CC <= 7).
 */
(function (w) {
    'use strict';

    var DEFAULT_SPLIT_GAP_LIMIT = 60;

    function isUnsetGapValue(raw) {
        if (raw === undefined || raw === null || raw === '') return true;
        return typeof raw === 'boolean';
    }

    function parseGapLimitCandidate(raw) {
        if (isUnsetGapValue(raw)) return null;
        var num = Number(raw);
        if (!isFinite(num) || num < 0) return null;
        return num;
    }

    function firstValidGapLimit(candidates) {
        for (var i = 0; i < candidates.length; i++) {
            var parsed = parseGapLimitCandidate(candidates[i]);
            if (parsed !== null) return parsed;
        }
        return DEFAULT_SPLIT_GAP_LIMIT;
    }

    function resolveConfigSource(cfg) {
        if (cfg) return cfg;
        return w ? w.__CONFIG__ : null;
    }

    function resolveBootstrapSource(bootstrap) {
        if (bootstrap) return bootstrap;
        if (w && w.AppState) return w.AppState.bootstrap;
        return null;
    }

    function configuredSplitGapLimit(cfg, bootstrap) {
        var candidates = [];
        var activeCfg = resolveConfigSource(cfg);
        if (activeCfg) candidates.push(activeCfg.split_gap_limit);
        var activeBoot = resolveBootstrapSource(bootstrap);
        if (activeBoot) candidates.push(activeBoot.split_gap_limit);
        if (activeBoot && activeBoot.ui_config) candidates.push(activeBoot.ui_config.split_gap_limit);
        return firstValidGapLimit(candidates);
    }

    function isPairingCellClass(cell) {
        if (!cell || !cell.classList) return false;
        return cell.classList.contains('col-lemma') || cell.classList.contains('col-inflected');
    }

    function pairingColumnTargets(colCfg) {
        var cfg = colCfg || {};
        var lemmaCol = String(cfg.lemmaCol || 'WordSource').trim().toLowerCase();
        var inflectedCol = String(cfg.inflectedCol || 'WordSourceInflectedForm').trim().toLowerCase();
        return ['wordsource', 'wordsourceinflectedform', lemmaCol, inflectedCol];
    }

    function isPairingEditableColumn(colName, cell, colCfg) {
        var colLower = String(colName || '').trim().toLowerCase();
        if (pairingColumnTargets(colCfg).indexOf(colLower) !== -1) return true;
        return isPairingCellClass(cell);
    }

    function cleanPairingTokenWord(raw) {
        var txt = String(raw || '').trim().toLowerCase();
        return txt.replace(/^[^\p{L}\p{N}]+|[^\p{L}\p{N}]+$/gu, '').replace(/[^\p{L}\p{N}'’‘`´ʼ]/gu, '');
    }

    /** Preserves exact /[-._]/ exclusion parity with Python SINGLE_WORD_DELIMITERS. */
    function splitPairingFormWords(form) {
        var trimmed = String(form || '').trim();
        if (!trimmed || /[-._]/.test(trimmed)) return [];
        if (!/[\s+]/.test(trimmed)) {
            var single = cleanPairingTokenWord(trimmed);
            return single ? [single] : [];
        }
        return trimmed.split(/[\s+]+/).map(cleanPairingTokenWord).filter(Boolean);
    }

    function addUniquePairingWord(words, seen, word) {
        if (word && !seen[word]) {
            seen[word] = true;
            words.push(word);
        }
    }

    function collectSinglePairingWords(text) {
        var forms = String(text || '').split(',');
        var seen = {};
        var words = [];
        for (var i = 0; i < forms.length; i++) {
            var form = forms[i].trim();
            if (form && !/[\s+]/.test(form)) addUniquePairingWord(words, seen, cleanPairingTokenWord(form));
        }
        return words;
    }

    function resolveSpanVisualAttr(sp, fallbackIdx) {
        var rawIdx = sp.getAttribute('data-word-idx');
        if (rawIdx !== null && rawIdx !== '') return String(rawIdx);
        var rawOrder = sp.getAttribute('data-order');
        return String(rawOrder !== null ? rawOrder : fallbackIdx);
    }

    function spanRecordFromElement(sp, fallbackIdx) {
        var sentAttr = sp.getAttribute('data-sentence-idx');
        var sentNum = (sentAttr !== null && sentAttr !== '') ? Number(sentAttr) : 1;
        var rawLc = sp.getAttribute('data-lower-clean');
        return {
            span: sp,
            visual: resolveSpanVisualAttr(sp, fallbackIdx),
            lower: cleanPairingTokenWord(rawLc !== null ? rawLc : sp.textContent),
            sentIdx: sentNum
        };
    }

    function collectSourceSpanRecords(rowSentIdx) {
        if (typeof document === 'undefined') return [];
        var sc = document.getElementById('source-container');
        if (!sc) return [];
        var spans = sc.querySelectorAll('span.word');
        var out = [];
        for (var i = 0; i < spans.length; i++) {
            var rec = spanRecordFromElement(spans[i], i);
            if (rowSentIdx > 0 && rec.sentIdx !== rowSentIdx) continue;
            rec.ordinal = out.length;
            out.push(rec);
        }
        return out;
    }

    function matchingSpanOrdinals(word, spanRecords) {
        var list = [];
        for (var i = 0; i < spanRecords.length; i++) {
            if (spanRecords[i].lower === word) list.push(i);
        }
        return list;
    }

    function collectWordOrdinals(words, spanRecords) {
        var occs = [];
        for (var wIdx = 0; wIdx < words.length; wIdx++) {
            var list = matchingSpanOrdinals(words[wIdx], spanRecords);
            if (list.length === 0) return null;
            occs.push(list);
        }
        return occs;
    }

    function isValidTupleStep(pos, prevIdx, spanRecords, gapLimit) {
        if (prevIdx === null) return true;
        if (pos <= prevIdx || pos - prevIdx > gapLimit) return false;
        return spanRecords[pos].sentIdx === spanRecords[prevIdx].sentIdx;
    }

    function backtrackAnchoredTuples(occs, spanRecords, gapLimit, step, cur, out) {
        if (step === occs.length) {
            out.push(cur.slice());
            return;
        }
        var prevIdx = cur.length ? cur[cur.length - 1] : null;
        var candidates = occs[step];
        for (var i = 0; i < candidates.length; i++) {
            var pos = candidates[i];
            if (!isValidTupleStep(pos, prevIdx, spanRecords, gapLimit)) continue;
            cur.push(pos);
            backtrackAnchoredTuples(occs, spanRecords, gapLimit, step + 1, cur, out);
            cur.pop();
        }
    }

    function findNextOccurrenceInSentence(p0, s0, p0Occs, spanRecords) {
        for (var i = 0; i < p0Occs.length; i++) {
            var q = p0Occs[i];
            if (q > p0 && spanRecords[q].sentIdx === s0) return q;
        }
        return Infinity;
    }

    function twoWordTupleScore(t, p0Occs, spanRecords) {
        var p0 = t[0];
        var p1 = t[1];
        var nextP0 = findNextOccurrenceInSentence(p0, spanRecords[p0].sentIdx, p0Occs, spanRecords);
        return (p1 < nextP0) ? [0, p0, -p1] : [1, p1 - p0, p0];
    }

    function compareTwoWordTuples(a, b, p0Occs, spanRecords) {
        var sa = twoWordTupleScore(a, p0Occs, spanRecords);
        var sb = twoWordTupleScore(b, p0Occs, spanRecords);
        if (sa[0] !== sb[0]) return sa[0] - sb[0];
        return (sa[1] !== sb[1]) ? (sa[1] - sb[1]) : (sa[2] - sb[2]);
    }

    function compareMultiWordTuples(a, b) {
        var spanDiff = (a[a.length - 1] - a[0]) - (b[b.length - 1] - b[0]);
        return spanDiff !== 0 ? spanDiff : (a[0] - b[0]);
    }

    function tupleOverlapsUsed(tuple, used) {
        for (var i = 0; i < tuple.length; i++) {
            if (used[tuple[i]]) return true;
        }
        return false;
    }

    function mapSelectedTuple(tuple, used, spanRecords) {
        var mapped = [];
        for (var j = 0; j < tuple.length; j++) {
            used[tuple[j]] = true;
            mapped.push(spanRecords[tuple[j]]);
        }
        return mapped;
    }

    function selectNonOverlappingTuples(validTuples, spanRecords) {
        var used = {};
        var selected = [];
        for (var i = 0; i < validTuples.length; i++) {
            var tuple = validTuples[i];
            if (!tupleOverlapsUsed(tuple, used)) {
                selected.push(mapSelectedTuple(tuple, used, spanRecords));
            }
        }
        return selected;
    }

    function sortAnchoredTuples(valid, words, occs, spanRecords) {
        if (words.length === 2) {
            valid.sort(function (a, b) { return compareTwoWordTuples(a, b, occs[0], spanRecords); });
            return;
        }
        valid.sort(compareMultiWordTuples);
    }

    function findAnchoredPairingTuples(words, spanRecords, gapLimit) {
        if (!words || words.length < 2) return [];
        var occs = collectWordOrdinals(words, spanRecords);
        if (!occs) return [];
        var valid = [];
        backtrackAnchoredTuples(occs, spanRecords, gapLimit, 0, [], valid);
        if (!valid.length) return [];
        sortAnchoredTuples(valid, words, occs, spanRecords);
        return selectNonOverlappingTuples(valid, spanRecords);
    }

    function findMultiWordTuplesInText(text, spanRecords, gapLimit) {
        var forms = String(text || '').split(',');
        var allTuples = [];
        for (var i = 0; i < forms.length; i++) {
            var words = splitPairingFormWords(forms[i]);
            if (words.length < 2) continue;
            var tuples = findAnchoredPairingTuples(words, spanRecords, gapLimit);
            for (var t = 0; t < tuples.length; t++) allTuples.push(tuples[t]);
        }
        return allTuples;
    }

    function resolveRowAnchoredTuples(inflectedText, lemmaText, spanRecords, gapLimit) {
        var matched = findMultiWordTuplesInText(inflectedText, spanRecords, gapLimit);
        if (matched.length > 0) return matched;
        return findMultiWordTuplesInText(lemmaText, spanRecords, gapLimit);
    }

    function createTokenMapEntry(rec) {
        var textVal = rec.span.textContent;
        if (!textVal) textVal = rec.lower;
        return {
            text: textVal,
            lower_clean: rec.lower,
            visual_idx: Number(rec.visual),
            source_sentence_idx: rec.sentIdx,
            is_word: true,
            row_ids: [],
            atomic_row_ids: [],
            bound_visual_idxs_by_row: {}
        };
    }

    function indexTokenMapByVisual(tokenMap) {
        var tokByVisual = Object.create(null);
        for (var i = 0; i < tokenMap.length; i++) {
            var tok = tokenMap[i];
            if (tok && tok.visual_idx != null) tokByVisual[String(tok.visual_idx)] = tok;
        }
        return tokByVisual;
    }

    function ensureTokenMapEntries(tokenMap, spanRecords) {
        var tokByVisual = indexTokenMapByVisual(tokenMap);
        for (var j = 0; j < spanRecords.length; j++) {
            var rec = spanRecords[j];
            if (!tokByVisual[rec.visual]) {
                tokByVisual[rec.visual] = createTokenMapEntry(rec);
                tokenMap.push(tokByVisual[rec.visual]);
            }
        }
        return tokByVisual;
    }

    function filterOutRowIds(list, groupSet) {
        if (!Array.isArray(list)) return [];
        return list.filter(function (id) { return !groupSet[String(id)]; });
    }

    function appendRowIdIfMissing(list, rowIdNum) {
        var target = Array.isArray(list) ? list : [];
        for (var i = 0; i < target.length; i++) {
            if (String(target[i]) === String(rowIdNum)) return target;
        }
        target.push(rowIdNum);
        return target;
    }

    function removeTokenRowOwnership(tok, groupSet) {
        tok.row_ids = filterOutRowIds(tok.row_ids, groupSet);
        tok.atomic_row_ids = filterOutRowIds(tok.atomic_row_ids, groupSet);
        tok.compound_row_ids = filterOutRowIds(tok.compound_row_ids, groupSet);
        if (tok.atomic_id != null && groupSet[String(tok.atomic_id)]) {
            tok.atomic_id = tok.atomic_row_ids.length ? tok.atomic_row_ids[0] : undefined;
        }
    }

    function addTokenRowOwnership(tok, rowIdNum, lemmaText) {
        tok.row_ids = appendRowIdIfMissing(tok.row_ids, rowIdNum);
        tok.atomic_row_ids = appendRowIdIfMissing(tok.atomic_row_ids, rowIdNum);
        if (tok.atomic_id === undefined || tok.atomic_id === null) tok.atomic_id = rowIdNum;
        if (!tok.lemma && lemmaText) tok.lemma = lemmaText;
    }

    function tokenReferencesGroup(tok, groupSet) {
        var ids = (tok.row_ids || []).concat(tok.atomic_row_ids || []);
        for (var i = 0; i < ids.length; i++) {
            if (groupSet[String(ids[i])]) return true;
        }
        return false;
    }

    function clearTokenBoundRows(tok, vKey, groupSet, prevOwned) {
        var boundMap = tok.bound_visual_idxs_by_row;
        if (!boundMap || typeof boundMap !== 'object') return;
        for (var gId in groupSet) {
            if (Object.prototype.hasOwnProperty.call(boundMap, gId)) {
                prevOwned[vKey] = tok;
                delete boundMap[gId];
            }
        }
    }

    function clearRowPairingFromTokenMap(tokenMap, groupSet) {
        var prevOwned = {};
        for (var i = 0; i < tokenMap.length; i++) {
            var tok = tokenMap[i];
            if (!tok) continue;
            var vKey = String(tok.visual_idx);
            if (tokenReferencesGroup(tok, groupSet)) prevOwned[vKey] = tok;
            clearTokenBoundRows(tok, vKey, groupSet, prevOwned);
        }
        return prevOwned;
    }

    function assignPairedTokenVisuals(tok, rowIdNum, tupleVisuals, lemmaText) {
        addTokenRowOwnership(tok, rowIdNum, lemmaText);
        if (!tok.bound_visual_idxs_by_row || typeof tok.bound_visual_idxs_by_row !== 'object') {
            tok.bound_visual_idxs_by_row = {};
        }
        tok.bound_visual_idxs_by_row[String(rowIdNum)] = tupleVisuals.slice();
    }

    function attachPairedTuplesToTokenMap(matchedTuples, rowIdNum, groupSet, lemmaText, tokByVisual, prevOwned) {
        var keptVisuals = {};
        for (var t = 0; t < matchedTuples.length; t++) {
            var tuple = matchedTuples[t];
            var tupleVisuals = tuple.map(function (rec) { return Number(rec.visual); });
            for (var j = 0; j < tuple.length; j++) {
                var rec = tuple[j];
                keptVisuals[rec.visual] = true;
                assignPairedTokenVisuals(tokByVisual[rec.visual], rowIdNum, tupleVisuals, lemmaText);
            }
        }
        for (var prevVis in prevOwned) {
            if (!keptVisuals[prevVis]) removeTokenRowOwnership(prevOwned[prevVis], groupSet);
        }
    }

    function reconcileUnpairedTokenMap(prevOwned, keepLowerSet, rowIdNum, groupSet, lemmaText, spanRecords, tokByVisual) {
        var hasOwner = false;
        for (var prevVis in prevOwned) {
            var tok = prevOwned[prevVis];
            var tokLc = cleanPairingTokenWord(tok.lower_clean || tok.text);
            if (keepLowerSet[tokLc]) hasOwner = true;
            else removeTokenRowOwnership(tok, groupSet);
        }
        if (hasOwner) return;
        for (var i = 0; i < spanRecords.length; i++) {
            var rec = spanRecords[i];
            if (keepLowerSet[rec.lower]) addTokenRowOwnership(tokByVisual[rec.visual], rowIdNum, lemmaText);
        }
    }

    function nonEmptyArray(arr) {
        return Array.isArray(arr) && arr.length > 0;
    }

    function tokenHasAnyRow(tok) {
        if (!tok) return false;
        return nonEmptyArray(tok.row_ids) || nonEmptyArray(tok.atomic_row_ids);
    }

    function resolveSpanBaseClass(tok, hasPairedBoundVisualsFn) {
        var paired = Boolean(tok && hasPairedBoundVisualsFn(tok));
        if (tok) tok.is_paired = paired;
        if (paired) return 'highlight-purple';
        return tokenHasAnyRow(tok) ? 'highlight-orange' : 'not-connected';
    }

    function reapplySourceSpanBaseClasses(spanRecords, tokByVisual, hasPairedBoundVisualsFn) {
        for (var i = 0; i < spanRecords.length; i++) {
            var rec = spanRecords[i];
            var nextCls = resolveSpanBaseClass(tokByVisual[rec.visual], hasPairedBoundVisualsFn);
            rec.span.classList.remove('highlight-purple', 'highlight-orange', 'not-connected');
            rec.span.classList.add(nextCls);
            if (nextCls === 'not-connected') {
                rec.span.classList.remove('highlight-purple-active', 'highlight-orange-active');
            }
        }
    }

    function collectDisconnectedVisuals(spanRecords) {
        var disconnected = {};
        for (var i = 0; i < spanRecords.length; i++) {
            if (spanRecords[i].span.classList.contains('not-connected')) {
                disconnected[spanRecords[i].visual] = true;
            }
        }
        return disconnected;
    }

    function pruneStaleNotConnectedSelections(spanRecords) {
        if (!w || !w.AppState || !Array.isArray(w.AppState.activeTokenSelections)) return;
        var disconnected = collectDisconnectedVisuals(spanRecords);
        w.AppState.activeTokenSelections = w.AppState.activeTokenSelections.filter(function (item) {
            return item && !disconnected[String(item.visual_idx)];
        });
    }

    function fallbackDomGroupIds(tr) {
        var ids = [];
        var mainId = tr.getAttribute('data-row-id');
        if (mainId !== null && mainId !== '') ids.push(String(mainId));
        var allAttr = tr.getAttribute('data-all-row-ids') || '';
        allAttr.split(',').forEach(function (part) {
            var trimmed = part.trim();
            if (trimmed && ids.indexOf(trimmed) === -1) ids.push(trimmed);
        });
        return ids;
    }

    function isDomElementTarget(target) {
        return Boolean(target && typeof target.getAttribute === 'function');
    }

    function readGroupIdsFromTarget(targetOrIds, getRowGroupIdsFn) {
        if (Array.isArray(targetOrIds)) return targetOrIds.map(String);
        if (isDomElementTarget(targetOrIds)) {
            if (typeof getRowGroupIdsFn === 'function') return getRowGroupIdsFn(targetOrIds).map(String);
            return fallbackDomGroupIds(targetOrIds);
        }
        if (targetOrIds !== undefined && targetOrIds !== null) return [String(targetOrIds)];
        return [];
    }

    function buildGroupIdSet(ids) {
        var groupSet = {};
        for (var i = 0; i < ids.length; i++) {
            groupSet[String(ids[i])] = true;
        }
        return groupSet;
    }

    function syncCardWordsHighlightOnly(words, groupSet, nextCls) {
        if (!Array.isArray(words)) return;
        for (var idx = 0; idx < words.length; idx++) {
            var word = words[idx];
            if (word && groupSet[String(word.row_id)] && word.highlight_class !== nextCls) {
                word.highlight_class = nextCls;
                word.row_html = null;
            }
        }
    }

    function syncCardHighlightOnly(targetOrIds, isPaired, getRowGroupIdsFn) {
        var tabs = w ? w.WorkspaceTabs : null;
        var cards = (tabs && tabs.getCards) ? tabs.getCards() : null;
        if (!Array.isArray(cards)) return;
        var groupSet = buildGroupIdSet(readGroupIdsFromTarget(targetOrIds, getRowGroupIdsFn));
        var nextCls = isPaired ? 'highlight-purple' : 'highlight-orange';
        for (var c = 0; c < cards.length; c++) {
            syncCardWordsHighlightOnly(cards[c].words, groupSet, nextCls);
        }
    }

    function syncCardWordsEdit(words, groupSet, lemmaText, inflectedText, nextCls) {
        if (!Array.isArray(words)) return;
        for (var idx = 0; idx < words.length; idx++) {
            var word = words[idx];
            if (word && groupSet[String(word.row_id)]) {
                word.lemma = lemmaText;
                word.inflected = inflectedText;
                word.highlight_class = nextCls;
                word.row_html = null;
            }
        }
    }

    function syncActiveCardWordEdit(targetOrIds, lemmaText, inflectedText, isPaired, getRowGroupIdsFn) {
        var tabs = w ? w.WorkspaceTabs : null;
        var cards = (tabs && tabs.getCards) ? tabs.getCards() : null;
        if (!Array.isArray(cards)) return;
        var groupSet = buildGroupIdSet(readGroupIdsFromTarget(targetOrIds, getRowGroupIdsFn));
        var nextCls = isPaired ? 'highlight-purple' : 'highlight-orange';
        for (var c = 0; c < cards.length; c++) {
            syncCardWordsEdit(cards[c].words, groupSet, lemmaText, inflectedText, nextCls);
        }
    }

    function buildKeepLowerSet(inflectedText, lemmaText) {
        var keep = {};
        collectSinglePairingWords(inflectedText).concat(collectSinglePairingWords(lemmaText)).forEach(function (word) {
            keep[word] = true;
        });
        return keep;
    }

    function readCellPlainText(tr, clsName, cfgName, aliases, findSemanticCellFn) {
        var cell = findSemanticCellFn(tr, clsName, cfgName, aliases);
        if (!cell) return '';
        return (cell.textContent || cell.innerText || '').trim();
    }

    function updatePairingTokenMap(ctx, spanRecords, rowIdNum, groupIds, lemmaText, inflectedText, matchedTuples) {
        var groupSet = buildGroupIdSet(groupIds);
        var tokByVisual = ensureTokenMapEntries(ctx.tokenMap, spanRecords);
        var prevOwned = clearRowPairingFromTokenMap(ctx.tokenMap, groupSet);
        if (matchedTuples.length > 0) {
            attachPairedTuplesToTokenMap(matchedTuples, rowIdNum, groupSet, lemmaText, tokByVisual, prevOwned);
        } else {
            reconcileUnpairedTokenMap(prevOwned, buildKeepLowerSet(inflectedText, lemmaText), rowIdNum, groupSet, lemmaText, spanRecords, tokByVisual);
        }
        return tokByVisual;
    }

    function updatePairingVisuals(tr, rowIdNum, lemmaText, inflectedText, spanRecords, matchedTuples, ctx) {
        var isPaired = matchedTuples.length > 0;
        var groupIds = readGroupIdsFromTarget(tr, ctx.getRowGroupIds);
        var tokByVisual = updatePairingTokenMap(ctx, spanRecords, rowIdNum, groupIds, lemmaText, inflectedText, matchedTuples);
        reapplySourceSpanBaseClasses(spanRecords, tokByVisual, ctx.hasPairedBoundVisuals);
        pruneStaleNotConnectedSelections(spanRecords);
        tr.classList.remove('highlight-purple', 'highlight-orange');
        tr.classList.add(isPaired ? 'highlight-purple' : 'highlight-orange');
        syncCardHighlightOnly(groupIds, isPaired, ctx.getRowGroupIds);
        ctx.updateRowStyles();
        ctx.updateBidirectionalHighlights();
    }

    function reevaluateRowPairingHighlight(tr, ctx) {
        if (!tr) return;
        var rowIdNum = parseInt(String(tr.getAttribute('data-row-id')), 10);
        if (isNaN(rowIdNum)) return;
        var lemmaText = readCellPlainText(tr, 'col-lemma', ctx.lemmaColName, ['WordSource', 'lemma'], ctx.findSemanticCell);
        var inflectedText = readCellPlainText(tr, 'col-inflected', ctx.inflectedColName, ['WordSourceInflectedForm', 'inflected'], ctx.findSemanticCell);
        var sentAttr = tr.getAttribute('data-sentence-idx');
        var spanRecords = collectSourceSpanRecords(sentAttr ? Number(sentAttr) : 0);
        var matchedTuples = resolveRowAnchoredTuples(inflectedText, lemmaText, spanRecords, configuredSplitGapLimit());
        updatePairingVisuals(tr, rowIdNum, lemmaText, inflectedText, spanRecords, matchedTuples, ctx);
    }

    var api = {
        DEFAULT_SPLIT_GAP_LIMIT: DEFAULT_SPLIT_GAP_LIMIT,
        configuredSplitGapLimit: configuredSplitGapLimit,
        isPairingEditableColumn: isPairingEditableColumn,
        splitPairingFormWords: splitPairingFormWords,
        resolveRowAnchoredTuples: resolveRowAnchoredTuples,
        syncActiveCardWordEdit: syncActiveCardWordEdit,
        reevaluateRowPairingHighlight: reevaluateRowPairingHighlight
    };

    if (w) {
        w.PairingHighlight = api;
        w.configuredSplitGapLimit = configuredSplitGapLimit;
    }

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;
    }
})(typeof window !== 'undefined' ? window : null);
