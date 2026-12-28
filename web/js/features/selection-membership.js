/**
 * @file selection-membership.js
 * Pure, zero-DOM helpers for exact Overview & occurrence membership keys,
 * overlay reconciliation, hydration target validation, and legacy tag ambiguity guards.
 */
(function () {
    'use strict';

    var _SEL_MEM_QUALIFIED_RE = /^(\d+:\d+):(.+)$/;
    var _SEL_MEM_BOUNDARY_WS_RE = /^[\s\u0085\ufeff]+|[\s\u0085\ufeff]+$/g;
    var _SEL_MEM_HAS_OWN = Object.prototype.hasOwnProperty;

    function selMemNfcString(raw) {
        if (typeof raw !== 'string') return '';
        return typeof raw.normalize === 'function' ? raw.normalize('NFC') : raw;
    }

    function selMemVerbatimLemmaKey(raw) {
        return selMemNfcString(raw).replace(_SEL_MEM_BOUNDARY_WS_RE, '');
    }

    function selMemNormalizeLemmaKey(raw) {
        return selMemVerbatimLemmaKey(raw).toLowerCase();
    }

    function selMemIsMissing(val) {
        return val === undefined || val === null;
    }

    function selMemCoordKey(sentenceIdx, tokenOrder) {
        if (selMemIsMissing(sentenceIdx) || selMemIsMissing(tokenOrder)) return '';
        var sStr = String(sentenceIdx).trim();
        var tStr = String(tokenOrder).trim();
        if (!/^[0-9]+$/.test(sStr) || !/^[0-9]+$/.test(tStr)) return '';
        return Number(sStr) + ':' + Number(tStr);
    }

    function selMemBaseCoordFromKey(key) {
        var m = String(key || '').match(_SEL_MEM_QUALIFIED_RE);
        return m ? m[1] : '';
    }

    function selMemQualifiedKey(baseKey, lemmaKey, isShared) {
        if (!baseKey) return '';
        return (isShared && lemmaKey) ? (baseKey + ':' + lemmaKey) : baseKey;
    }

    function selMemExplicitTargetLemma(obj) {
        if (!obj || typeof obj.target_lemma !== 'string') return '';
        return selMemVerbatimLemmaKey(obj.target_lemma);
    }

    function selMemMatchTargetItem(item, coordKey) {
        var clean = selMemExplicitTargetLemma(item);
        if (!clean) return '';
        if (!coordKey) return clean;
        var itemKey = Number(item.sentence_idx) + ':' + Number(item.token_order);
        return itemKey === coordKey ? clean : '';
    }

    function selMemFindTargetLemmaForCoord(targets, coordKey) {
        if (!Array.isArray(targets)) return '';
        for (var i = 0; i < targets.length; i++) {
            var found = selMemMatchTargetItem(targets[i], coordKey);
            if (found) return found;
        }
        return '';
    }

    function selMemResolveWordLemmaKey(word, target, coordKey) {
        var explicit = selMemExplicitTargetLemma(target) || selMemExplicitTargetLemma(word);
        if (explicit) return explicit;
        var fromTargets = word ? selMemFindTargetLemmaForCoord(word.occurrence_targets, coordKey) : '';
        if (fromTargets) return fromTargets;
        return selMemNormalizeLemmaKey(word ? word.lemma : '');
    }

    function selMemEntryBaseCoord(entry) {
        if (!entry || typeof entry !== 'object') return '';
        return selMemCoordKey(entry.sentence_index, entry.token_order);
    }

    function selMemCountSharedBuckets(rawMap) {
        var counts = {};
        Object.keys(rawMap || {}).forEach(function (k) {
            var base = selMemEntryBaseCoord(rawMap[k]);
            if (base) counts[base] = (counts[base] || 0) + 1;
        });
        return counts;
    }

    function selMemKeySuffix(rawKey) {
        var m = String(rawKey || '').match(_SEL_MEM_QUALIFIED_RE);
        return (m && m[2]) ? selMemVerbatimLemmaKey(m[2]) : '';
    }

    function selMemExtractQualifier(rawKey, entry, isSharedCoord) {
        var explicit = selMemExplicitTargetLemma(entry) || selMemKeySuffix(rawKey);
        if (explicit) return explicit;
        if (isSharedCoord && entry && entry.lemma) {
            return selMemNormalizeLemmaKey(String(entry.lemma));
        }
        return '';
    }

    function selMemResolveMembershipKey(rawKey, entry, coordCounts) {
        var base = selMemEntryBaseCoord(entry);
        var isShared = Boolean(base && coordCounts && coordCounts[base] > 1);
        var lem = selMemExtractQualifier(rawKey, entry, isShared);
        if (base) return lem ? (base + ':' + lem) : base;
        return String(rawKey);
    }

    function selMemIsOccEntrySelected(entry) {
        if (entry && typeof entry === 'object') return Boolean(entry.selected);
        return Boolean(entry);
    }

    function selMemIsOvEntrySelected(entry) {
        if (!entry || typeof entry !== 'object') return Boolean(entry);
        return entry.selected === undefined ? true : Boolean(entry.selected);
    }

    function selMemNormalizeOccSection(rawOcc) {
        var out = {};
        var occCounts = selMemCountSharedBuckets(rawOcc);
        Object.keys(rawOcc || {}).forEach(function (k) {
            var entry = rawOcc[k];
            var key = selMemResolveMembershipKey(k, entry, occCounts);
            if (key) out[key] = selMemIsOccEntrySelected(entry);
        });
        return out;
    }

    function selMemNormalizeOvSection(rawOv) {
        var out = {};
        var ovCounts = selMemCountSharedBuckets(rawOv);
        Object.keys(rawOv || {}).forEach(function (k) {
            var entry = rawOv[k];
            var key = selMemResolveMembershipKey(k, entry, ovCounts);
            if (key && selMemIsOvEntrySelected(entry)) out[key] = true;
        });
        return out;
    }

    function selMemProjectFlatOverview(occurrences) {
        var overview = {};
        Object.keys(occurrences || {}).forEach(function (k) {
            if (occurrences[k]) overview[k] = true;
        });
        return overview;
    }

    function selMemNormalizeSharedMembership(membership, isFlatTsv) {
        if (!membership || typeof membership !== 'object') {
            return { occurrences: {}, overview_selections: {} };
        }
        var occ = selMemNormalizeOccSection(membership.occurrences);
        var ov = selMemNormalizeOvSection(membership.overview_selections);
        if (isFlatTsv && Object.keys(ov).length === 0) {
            ov = selMemProjectFlatOverview(occ);
        }
        return { occurrences: occ, overview_selections: ov };
    }

    function selMemDeleteBareAndChildren(merged, overlayMap, deletedBare) {
        if (Object.keys(deletedBare).length === 0) return;
        Object.keys(merged).forEach(function (subKey) {
            var base = selMemBaseCoordFromKey(subKey);
            if (base && deletedBare[base] && !overlayMap[subKey]) {
                delete merged[subKey];
            }
        });
    }

    function selMemApplyOverlayEntry(merged, overlayMap, key, deletedBare, qualifiedFalse) {
        if (overlayMap[key]) {
            merged[key] = true;
            return;
        }
        var base = selMemBaseCoordFromKey(key);
        if (base) {
            qualifiedFalse.push([key, base]);
            return;
        }
        delete merged[key];
        deletedBare[key] = true;
    }

    function selMemMergeOverlaySection(committedMap, overlayMap) {
        var merged = {};
        var deletedBare = {};
        var qualifiedFalse = [];
        Object.keys(committedMap || {}).forEach(function (k) {
            if (committedMap[k]) merged[k] = true;
        });
        Object.keys(overlayMap || {}).forEach(function (k) {
            selMemApplyOverlayEntry(merged, overlayMap, k, deletedBare, qualifiedFalse);
        });
        selMemDeleteBareAndChildren(merged, overlayMap, deletedBare);
        qualifiedFalse.forEach(function (entry) {
            if (merged[entry[1]]) merged[entry[0]] = false;
            else delete merged[entry[0]];
        });
        return merged;
    }

    function selMemIsSelectedInMap(map, keys, lemmaKey) {
        if (!map || !Array.isArray(keys)) return false;
        return keys.some(function (k) {
            var q = lemmaKey ? (k + ':' + lemmaKey) : '';
            if (q && _SEL_MEM_HAS_OWN.call(map, q)) return Boolean(map[q]);
            return Boolean(map[k]);
        });
    }

    function selMemHasOverlayForKeys(overlayMap, keys, lemmaKey) {
        if (!overlayMap || !Array.isArray(keys)) return false;
        return keys.some(function (k) {
            var q = lemmaKey ? (k + ':' + lemmaKey) : '';
            return (q && _SEL_MEM_HAS_OWN.call(overlayMap, q)) || _SEL_MEM_HAS_OWN.call(overlayMap, k);
        });
    }

    function selMemValidateHydrationSingleTarget(target, rowIdx, parseIntFn) {
        if (!target || typeof target !== 'object') {
            throw new Error('Malformed occurrence target at row ' + rowIdx);
        }
        var sVal = parseIntFn(target.sentence_idx, 'occurrence sentence_idx', rowIdx, 1);
        var tVal = parseIntFn(target.token_order, 'occurrence token_order', rowIdx, 0);
        var out = { sentence_idx: Number(sVal), token_order: Number(tVal) };
        if (target.target_lemma !== undefined && target.target_lemma !== null) {
            var clean = selMemVerbatimLemmaKey(target.target_lemma);
            if (!clean) {
                throw new Error('Invalid occurrence target_lemma at row ' + rowIdx);
            }
            out.target_lemma = clean;
        }
        return out;
    }

    function selMemValidateHydrationTargets(targets, rowIdx, parseIntFn) {
        if (!Array.isArray(targets) || targets.length === 0) {
            throw new Error('Missing occurrence targets for grouped row ' + rowIdx);
        }
        return targets.map(function (target) {
            return selMemValidateHydrationSingleTarget(target, rowIdx, parseIntFn);
        });
    }

    function selMemSingleTargetLemma(targets) {
        if (!Array.isArray(targets) || targets.length !== 1) return '';
        return selMemExplicitTargetLemma(targets[0]);
    }

    function selMemEventTargetLemma(data) {
        if (!data || typeof data !== 'object') return '';
        return selMemExplicitTargetLemma(data) || selMemSingleTargetLemma(data.occurrence_targets);
    }

    function selMemTagLemmaMatches(actualKey, eventLemma) {
        if (!eventLemma) return true;
        if (!actualKey) return false;
        return actualKey === eventLemma || actualKey.toLowerCase() === eventLemma.toLowerCase();
    }

    function selMemHasNonEmptyField(val) {
        return val !== undefined && val !== null && String(val) !== '';
    }

    function selMemMatchesRowId(item, rowIdStr) {
        if (!rowIdStr) return false;
        return String(item.rowId) === rowIdStr || item.allIds.indexOf(rowIdStr) !== -1;
    }

    function selMemMatchesOverviewTokenOnly(item, tokStr) {
        if (String(item.tokenOrder) === tokStr) return true;
        var numStr = String(Number(tokStr));
        return item.keys.some(function (k) { return k.split(':')[1] === numStr; });
    }

    function selMemMatchesOverviewTagCoord(item, data) {
        var hasTok = selMemHasNonEmptyField(data.token_order);
        if (hasTok && selMemHasNonEmptyField(data.target_sentence_idx)) {
            var key = Number(data.target_sentence_idx) + ':' + Number(data.token_order);
            return { matched: item.keys.indexOf(key) !== -1, targetKey: key };
        }
        if (hasTok) {
            return { matched: selMemMatchesOverviewTokenOnly(item, String(data.token_order)), targetKey: '' };
        }
        var ovRowId = selMemHasNonEmptyField(data.row_id) ? String(data.row_id) : '';
        return { matched: selMemMatchesRowId(item, ovRowId), targetKey: '' };
    }

    function selMemChildSentMatches(item, data, hasSent) {
        if (!hasSent || !selMemHasNonEmptyField(item.sentIdx)) return true;
        return String(item.sentIdx) === String(data.sentence_idx);
    }

    function selMemMatchesChildTagCoord(item, data) {
        var hasSent = selMemHasNonEmptyField(data.sentence_idx);
        if (selMemHasNonEmptyField(data.token_order) && hasSent) {
            var key = Number(data.sentence_idx) + ':' + Number(data.token_order);
            var hit = String(item.tokenOrder) === String(data.token_order) && String(item.sentIdx) === String(data.sentence_idx);
            return { matched: hit, targetKey: key };
        }
        var targetRowId = selMemHasNonEmptyField(data.row_id) ? String(data.row_id) : '';
        if (!selMemMatchesRowId(item, targetRowId)) return { matched: false, targetKey: '' };
        return { matched: selMemChildSentMatches(item, data, hasSent), targetKey: '' };
    }

    function selMemMatchTagEventItem(item, data, resolveLemmaFn) {
        var hasSent = selMemHasNonEmptyField(data.sentence_idx);
        var eventIsOv = Boolean(data.overview) || (hasSent && Number(data.sentence_idx) === 0);
        if (eventIsOv !== Boolean(item.isOverview)) return false;
        var res = eventIsOv ? selMemMatchesOverviewTagCoord(item, data) : selMemMatchesChildTagCoord(item, data);
        if (!res.matched) return false;
        return selMemTagLemmaMatches(resolveLemmaFn(res.targetKey), selMemEventTargetLemma(data));
    }

    function selMemHasExplicitTagTargetLemma(data) {
        if (selMemEventTargetLemma(data)) return true;
        if (!data || !Array.isArray(data.occurrence_targets) || !data.occurrence_targets.length) return false;
        return data.occurrence_targets.every(function (t) {
            return Boolean(selMemExplicitTargetLemma(t));
        });
    }

    function selMemIsAmbiguousTagMatch(data, matchedKeys) {
        if (!Array.isArray(matchedKeys) || matchedKeys.length <= 1) return false;
        if (selMemHasExplicitTagTargetLemma(data)) return false;
        var seen = {};
        var distinct = 0;
        for (var i = 0; i < matchedKeys.length; i++) {
            var k = String(matchedKeys[i] || '');
            if (!_SEL_MEM_HAS_OWN.call(seen, k)) {
                seen[k] = true;
                distinct += 1;
            }
        }
        return distinct > 1;
    }

    window.SelectionMembership = {
        verbatimLemmaKey: selMemVerbatimLemmaKey,
        normalizeLemmaKey: selMemNormalizeLemmaKey,
        baseCoordFromKey: selMemBaseCoordFromKey,
        qualifiedKey: selMemQualifiedKey,
        findTargetLemmaForCoord: selMemFindTargetLemmaForCoord,
        resolveWordLemmaKey: selMemResolveWordLemmaKey,
        extractQualifier: selMemExtractQualifier,
        normalizeSharedMembership: selMemNormalizeSharedMembership,
        mergeOverlaySection: selMemMergeOverlaySection,
        isSelectedInMap: selMemIsSelectedInMap,
        hasOverlayForKeys: selMemHasOverlayForKeys,
        validateHydrationTargets: selMemValidateHydrationTargets,
        eventTargetLemma: selMemEventTargetLemma,
        matchTagEventItem: selMemMatchTagEventItem,
        isAmbiguousTagMatch: selMemIsAmbiguousTagMatch
    };
})();
