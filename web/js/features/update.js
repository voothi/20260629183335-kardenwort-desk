/** Update owns its read and observed recovery; effects are supplied by the host. */
(function () {
    'use strict';
    var WORK_STATES = ['complete', 'pending', 'missing', 'failed', 'unknown'];
    var BUCKET_KEYS = ['failed', 'missing', 'unknown'];
    var CMD_OUTCOMES = ['succeeded', 'skipped', 'refused', 'failed', 'unknown', 'saved_view_failed'];
    var COVERAGE_VERSION = 1;
    var MAX_COORD_INT = 2147483647;
    var MAX_SAFE_REV = Number.MAX_SAFE_INTEGER;
    var CANONICAL_UINT_RE = /^(?:0|[1-9][0-9]*)$/;

    function isPlainObject(value) {
        return value !== null && typeof value === 'object' && !Array.isArray(value);
    }
    function parseCanonicalUint(value) {
        if (typeof value === 'string' && CANONICAL_UINT_RE.test(value)) {
            var num = Number(value);
            return Number.isSafeInteger(num) ? num : null;
        }
        return null;
    }
    function parseStrictBoundedInt(value, minimum, maximum) {
        var parsed = typeof value === 'number'
            ? (Number.isSafeInteger(value) ? value : null)
            : parseCanonicalUint(value);
        if (parsed === null || parsed < minimum || parsed > maximum) return null;
        return parsed;
    }
    function coordinate(value, minimum) {
        return parseStrictBoundedInt(value, minimum, MAX_COORD_INT) !== null;
    }
    function strictCovRevision(value) {
        return parseStrictBoundedInt(value, 0, MAX_SAFE_REV) !== null;
    }
    function payload(response) {
        return response.data && response.data.data ? response.data.data : response.data;
    }
    function hasProjection(data) {
        return typeof data.translatedText === 'string' || validRows(data.rows) || Array.isArray(data.sentences);
    }
    function validRows(rows) {
        return isPlainObject(rows);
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
    function updateCoordPairKey(item) {
        return Number(item.sentence_idx) + ':' + Number(item.token_order);
    }
    function validIndexList(list, minimum) {
        if (!Array.isArray(list)) return false;
        var seen = Object.create(null);
        for (var i = 0; i < list.length; i++) {
            if (!coordinate(list[i], minimum)) return false;
            var key = String(Number(list[i]));
            if (seen[key]) return false;
            seen[key] = true;
        }
        return true;
    }
    function validateBucketEntry(key, values, seen) {
        if (BUCKET_KEYS.indexOf(key) === -1 || !validIndexList(values, 1) || !values.length) {
            throw new Error('Malformed unresolved work buckets');
        }
        values.forEach(function(idx) {
            var numKey = String(Number(idx));
            if (seen[numKey]) throw new Error('Duplicate index across unresolved work buckets');
            seen[numKey] = true;
        });
    }
    function validateBucketEntries(buckets) {
        if (!isPlainObject(buckets)) throw new Error('Malformed unresolved work buckets');
        var seen = Object.create(null);
        var keys = Object.keys(buckets);
        if (!keys.length) throw new Error('Malformed unresolved work buckets');
        keys.forEach(function(key) { validateBucketEntry(key, buckets[key], seen); });
        return seen;
    }
    function sortedUniqueNumbers(list) {
        return list.map(Number).sort(function(a, b) { return a - b; });
    }
    function expectedPrimaryBucket(buckets) {
        for (var i = 0; i < BUCKET_KEYS.length; i++) {
            if (Array.isArray(buckets[BUCKET_KEYS[i]])) return BUCKET_KEYS[i];
        }
        return null;
    }
    function assertBucketUnionMatches(text, seen) {
        var union = Object.keys(seen).map(Number).sort(function(a, b) { return a - b; });
        var expected = sortedUniqueNumbers(text.sentence_indices);
        if (JSON.stringify(union) !== JSON.stringify(expected)) {
            throw new Error('Unresolved work buckets disagree with sentence_indices');
        }
        if (BUCKET_KEYS.indexOf(text.state) !== -1 && text.state !== expectedPrimaryBucket(text.buckets)) {
            throw new Error('Unresolved work state violates bucket precedence');
        }
    }
    function validateBuckets(text) {
        if (text.buckets === undefined) return;
        if (text.state === 'complete' || text.state === 'pending') {
            throw new Error('Unexpected buckets for settled or pending text state');
        }
        assertBucketUnionMatches(text, validateBucketEntries(text.buckets));
    }
    function validateTextIndicesForState(text) {
        if (!validIndexList(text.sentence_indices, 1)) {
            throw new Error('Invalid recovery sentence identity');
        }
        if (text.state === 'complete' && text.sentence_indices.length) {
            throw new Error('Complete text evidence cannot list unresolved sentences');
        }
        var needsIndices = text.state === 'missing' || text.state === 'failed';
        if (needsIndices && !text.sentence_indices.length) {
            throw new Error('Missing recovery sentence identity');
        }
    }
    function validateTextEvidence(text) {
        if (!isPlainObject(text) || WORK_STATES.indexOf(text.state) === -1) {
            throw new Error('Invalid unresolved text evidence');
        }
        validateTextIndicesForState(text);
        validateBuckets(text);
    }
    function validOptionalLemma(value) {
        return value === undefined || value === null || typeof value === 'string';
    }
    function validateLemmaItem(item) {
        if (!isPlainObject(item) || WORK_STATES.indexOf(item.state) === -1) {
            throw new Error('Invalid unresolved lemma evidence');
        }
        if (!coordinate(item.sentence_idx, 1) || !coordinate(item.token_order, 0)) {
            throw new Error('Missing recovery occurrence identity');
        }
        if (!validOptionalLemma(item.target_lemma)) {
            throw new Error('Invalid recovery target_lemma');
        }
    }
    function assertNoBlankLemmaCollision(coordLemmas) {
        Object.keys(coordLemmas).forEach(function(coord) {
            var set = coordLemmas[coord];
            if (set.count > 1 && set.hasBlank) {
                throw new Error('Ambiguous blank target_lemma sharing occurrence coordinate');
            }
        });
    }
    function registerLemmaFact(seen, coordLemmas, item, label) {
        var key = updateLemmaKey(item);
        if (seen[key] !== undefined) throw new Error('Duplicate ' + label + ' lemma identity');
        seen[key] = item.state;
        var coord = updateCoordPairKey(item);
        if (!coordLemmas[coord]) coordLemmas[coord] = {count: 0, hasBlank: false, hasNonBlank: false};
        coordLemmas[coord].count += 1;
        if (updateLemmaText(item)) coordLemmas[coord].hasNonBlank = true;
        else coordLemmas[coord].hasBlank = true;
    }
    function assertUniqueWorkLemmas(lemmas) {
        var seen = Object.create(null);
        var coordLemmas = Object.create(null);
        lemmas.forEach(function(item) {
            validateLemmaItem(item);
            registerLemmaFact(seen, coordLemmas, item, 'unresolved_work');
        });
        assertNoBlankLemmaCollision(coordLemmas);
        return {byKey: seen, coordLemmas: coordLemmas};
    }
    function validateWorkEvidence(work) {
        if (!isPlainObject(work) || !Array.isArray(work.lemmas)) {
            throw new Error('Invalid unresolved work evidence');
        }
        validateTextEvidence(work.text);
        assertUniqueWorkLemmas(work.lemmas);
    }
    function actionableTextIndices(text) {
        var buckets = text.buckets;
        if (!isPlainObject(buckets)) return text.sentence_indices.map(Number);
        var out = [];
        ['failed', 'missing'].forEach(function(key) {
            if (Array.isArray(buckets[key])) out = out.concat(buckets[key].map(Number));
        });
        return out.length ? out : text.sentence_indices.map(Number);
    }
    function textTarget(text) {
        validateTextEvidence(text);
        return text.state === 'missing' || text.state === 'failed';
    }
    function hasUnknownTextBucket(text) {
        var buckets = text.buckets;
        return Boolean(isPlainObject(buckets) && Array.isArray(buckets.unknown) && buckets.unknown.length);
    }
    function hasLemmaState(lemmas, state) {
        return lemmas.some(function(i) { return i.state === state; });
    }
    function observedWorkState(work) {
        if (work.text.state === 'pending' || hasLemmaState(work.lemmas, 'pending')) return 'pending';
        if (work.text.state === 'unknown' || hasUnknownTextBucket(work.text) || hasLemmaState(work.lemmas, 'unknown')) {
            return 'unknown';
        }
        return 'complete';
    }
    function targets(work) {
        if (!work) return {text: false, lemmas: []};
        validateWorkEvidence(work);
        var lemmas = work.lemmas.filter(function(item) { return item.state === 'missing' || item.state === 'failed'; });
        return {text: textTarget(work.text), lemmas: lemmas};
    }
    function optionalRevision(initialPayload) {
        var cov = initialPayload ? initialPayload.work_coverage : undefined;
        if (cov === undefined) return undefined;
        if (!isPlainObject(cov)) throw new Error('Malformed work coverage');
        if (cov.revision === undefined) return undefined;
        if (!strictCovRevision(cov.revision)) throw new Error('Invalid coverage revision');
        return Number(cov.revision);
    }
    function validateCoverageSentence(item) {
        return isPlainObject(item) && coordinate(item.sentence_index, 1) && WORK_STATES.indexOf(item.state) !== -1;
    }
    function validateCoverageLemma(item) {
        var validCoords = coordinate(item.sentence_idx, 1) && coordinate(item.token_order, 0);
        return isPlainObject(item) && validCoords && WORK_STATES.indexOf(item.state) !== -1 && validOptionalLemma(item.target_lemma);
    }
    function coverageOriginValid(cov, origin) {
        if (!origin || !origin.session) return true;
        return cov.session_zid === origin.session;
    }
    function coverageRevisionValid(cov, minRevision) {
        if (minRevision === undefined) return cov.revision === undefined || strictCovRevision(cov.revision);
        return strictCovRevision(cov.revision) && Number(cov.revision) >= Number(minRevision);
    }
    function indexCovSentenceStates(sentences) {
        var byIdx = Object.create(null);
        for (var i = 0; i < sentences.length; i++) {
            var item = sentences[i];
            if (!validateCoverageSentence(item)) {
                return {valid: false, reason: 'Malformed committed sentence coverage', byIdx: null};
            }
            var key = String(Number(item.sentence_index));
            if (byIdx[key] !== undefined) {
                return {valid: false, reason: 'Duplicate committed sentence coverage', byIdx: null};
            }
            byIdx[key] = item.state;
        }
        return {valid: true, reason: '', byIdx: byIdx};
    }
    function indexCovLemmaFacts(lemmas) {
        var byKey = Object.create(null);
        var coordLemmas = Object.create(null);
        for (var i = 0; i < lemmas.length; i++) {
            var item = lemmas[i];
            if (!validateCoverageLemma(item)) {
                return {valid: false, reason: 'Malformed committed lemma coverage', byKey: null, coordLemmas: null};
            }
            try {
                registerLemmaFact(byKey, coordLemmas, item, 'work_coverage');
            } catch (err) {
                return {valid: false, reason: err.message, byKey: null, coordLemmas: null};
            }
        }
        try {
            assertNoBlankLemmaCollision(coordLemmas);
        } catch (err) {
            return {valid: false, reason: err.message, byKey: null, coordLemmas: null};
        }
        return {valid: true, reason: '', byKey: byKey, coordLemmas: coordLemmas};
    }
    function validateCoverageArrays(cov) {
        if (typeof cov.truncated !== 'boolean') {
            return {valid: false, reason: 'Malformed committed coverage truncation flag'};
        }
        if (!Array.isArray(cov.sentences)) return {valid: false, reason: 'Malformed committed sentence coverage'};
        var sentRes = indexCovSentenceStates(cov.sentences);
        if (!sentRes.valid) return {valid: false, reason: sentRes.reason};
        if (!Array.isArray(cov.lemmas)) return {valid: false, reason: 'Malformed committed lemma coverage'};
        var lemRes = indexCovLemmaFacts(cov.lemmas);
        if (!lemRes.valid) return {valid: false, reason: lemRes.reason};
        return {
            valid: true,
            reason: '',
            truncated: Boolean(cov.truncated),
            sentMap: sentRes.byIdx,
            lemMap: lemRes.byKey,
            coordLemmas: lemRes.coordLemmas
        };
    }
    function validateCoverageHeader(cov, origin, minRevision) {
        if (!isPlainObject(cov)) return {valid: false, reason: 'Committed coverage evidence is unavailable'};
        if (cov.version !== COVERAGE_VERSION || cov.available !== true) {
            return {valid: false, reason: 'Committed coverage evidence is incompatible or unavailable'};
        }
        if (!coverageOriginValid(cov, origin)) {
            return {valid: false, reason: 'Committed coverage session origin mismatch'};
        }
        if (!coverageRevisionValid(cov, minRevision)) {
            return {valid: false, reason: 'Committed coverage revision is stale or invalid'};
        }
        return {valid: true, reason: ''};
    }
    function validateCoverage(cov, origin, minRevision) {
        var header = validateCoverageHeader(cov, origin, minRevision);
        if (!header.valid) return header;
        return validateCoverageArrays(cov);
    }
    function bucketStateForIndex(buckets, idxKey) {
        if (!isPlainObject(buckets)) return null;
        for (var i = 0; i < BUCKET_KEYS.length; i++) {
            var key = BUCKET_KEYS[i];
            if (Array.isArray(buckets[key]) && buckets[key].map(Number).indexOf(Number(idxKey)) !== -1) {
                return key;
            }
        }
        return null;
    }
    function expectedWorkSentenceState(text, idxKey) {
        var bState = bucketStateForIndex(text.buckets, idxKey);
        if (bState !== null) return bState;
        if (text.sentence_indices.map(Number).indexOf(Number(idxKey)) !== -1) return text.state;
        if (!text.sentence_indices.length && text.state === 'pending') return 'pending';
        return 'complete';
    }
    function hasMissingSentenceCoverage(text, covSentMap, truncated) {
        if (truncated) return false;
        return text.sentence_indices.some(function(idx) {
            return covSentMap[String(Number(idx))] === undefined;
        });
    }
    function hasUnknownNonEmptyCoverage(text, keys) {
        return text.state === 'unknown' && !text.sentence_indices.length && Boolean(keys.length);
    }
    function hasCompleteEmptyCoverage(text, keys, truncated) {
        return text.state === 'complete' && !truncated && !keys.length;
    }
    function hasSentenceCoverageConflict(text, covSentMap, truncated) {
        var keys = Object.keys(covSentMap);
        if (hasUnknownNonEmptyCoverage(text, keys)) return true;
        if (hasCompleteEmptyCoverage(text, keys, truncated)) return true;
        for (var i = 0; i < keys.length; i++) {
            if (expectedWorkSentenceState(text, keys[i]) !== covSentMap[keys[i]]) return true;
        }
        return hasMissingSentenceCoverage(text, covSentMap, truncated);
    }
    function blankCoordConflicts(item, covCoordLemmas) {
        var entry = covCoordLemmas[updateCoordPairKey(item)];
        if (!entry) return false;
        return updateLemmaText(item) ? entry.hasBlank : (entry.count > 1 || entry.hasNonBlank);
    }
    function workLemmaConflictsWithCov(item, covLemMap, covCoordLemmas, truncated) {
        var key = updateLemmaKey(item);
        if (covLemMap[key] !== undefined && item.state !== covLemMap[key]) return true;
        if (!truncated && covLemMap[key] === undefined) return true;
        return blankCoordConflicts(item, covCoordLemmas);
    }
    function isSessionPending(text) {
        return text.state === 'pending' && !text.sentence_indices.length;
    }
    function covLemmaMatchesWork(ck, covState, workMap, sessionPending) {
        if (covState === 'complete') return true;
        if (sessionPending && covState === 'pending' && workMap[ck] === undefined) return true;
        return workMap[ck] === covState;
    }
    function hasLemmaCoverageConflict(workLemmas, covLemMap, covCoordLemmas, truncated, sessionPending) {
        var workMap = Object.create(null);
        for (var i = 0; i < workLemmas.length; i++) {
            var item = workLemmas[i];
            workMap[updateLemmaKey(item)] = item.state;
            if (workLemmaConflictsWithCov(item, covLemMap, covCoordLemmas, truncated)) return true;
        }
        var covKeys = Object.keys(covLemMap);
        for (var j = 0; j < covKeys.length; j++) {
            var ck = covKeys[j];
            if (!covLemmaMatchesWork(ck, covLemMap[ck], workMap, sessionPending)) return true;
        }
        return false;
    }
    function hasValidCovFlags(cov) {
        return isPlainObject(cov) && cov.version === COVERAGE_VERSION
            && typeof cov.available === 'boolean' && typeof cov.truncated === 'boolean';
    }
    function assertInitialCovHeader(cov, origin) {
        if (!hasValidCovFlags(cov)) {
            throw new Error('Incompatible work_coverage envelope');
        }
        if (!coverageOriginValid(cov, origin)) throw new Error('Initial coverage session origin mismatch');
        if (!coverageRevisionValid(cov, undefined)) throw new Error('Invalid initial coverage revision');
    }
    function assertInitialCovAgreement(work, arrCheck) {
        if (hasSentenceCoverageConflict(work.text, arrCheck.sentMap, arrCheck.truncated)) {
            throw new Error('Initial coverage disagrees with unresolved text evidence');
        }
        if (hasLemmaCoverageConflict(
            work.lemmas, arrCheck.lemMap, arrCheck.coordLemmas, arrCheck.truncated, isSessionPending(work.text)
        )) {
            throw new Error('Initial coverage disagrees with unresolved lemma evidence');
        }
    }
    function validateInitialCovEnvelope(initialPayload, work, origin) {
        var cov = initialPayload ? initialPayload.work_coverage : undefined;
        if (cov === undefined) return;
        assertInitialCovHeader(cov, origin);
        if (!cov.available) return;
        var arrCheck = validateCoverageArrays(cov);
        if (!arrCheck.valid) throw new Error(arrCheck.reason);
        if (work) assertInitialCovAgreement(work, arrCheck);
    }
    function recoveryPlan(initialPayload, origin) {
        var rev = optionalRevision(initialPayload);
        var work = initialPayload ? initialPayload.unresolved_work : null;
        if (work === undefined || work === null) {
            validateInitialCovEnvelope(initialPayload, null, origin);
            return {text: false, textIndices: [], lemmas: [], observed: 'unknown', revision: rev};
        }
        var resolved = targets(work);
        validateInitialCovEnvelope(initialPayload, work, origin);
        return {
            text: resolved.text,
            textIndices: resolved.text ? actionableTextIndices(work.text) : [],
            lemmas: resolved.lemmas,
            observed: observedWorkState(work),
            revision: rev
        };
    }
    function transition(state, phase, message) {
        var allowed = {
            saving: ['reading', 'failed'],
            reading: ['recovering', 'succeeded', 'refreshed', 'failed', 'unknown'],
            recovering: ['succeeded', 'skipped', 'refused', 'partial', 'failed', 'saved_view_failed', 'unknown'],
            saved_view_failed: ['succeeded', 'failed', 'saving'],
            refreshed: ['saving'], skipped: ['saving'], refused: ['saving'],
            partial: ['saving'], failed: ['saving'], succeeded: ['saving'], unknown: []
        };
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
        var raw = isPlainObject(value) ? (value.status || value.phase) : '';
        if (raw === 'uncertain') return 'unknown';
        return CMD_OUTCOMES.indexOf(raw) !== -1 ? raw : 'unknown';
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
        if (state === 'pending' || (state === 'unknown' && !afterWork.text.sentence_indices.length)) return true;
        var still = afterWork.text.sentence_indices.map(Number);
        return requested.textIndices.some(function(idx) { return still.indexOf(idx) !== -1; });
    }
    function unresolvedLemmasRemain(requested, afterWork) {
        return requested.lemmas.some(function(reqItem) {
            return afterWork.lemmas.some(function(afterItem) {
                return afterItem.state !== 'complete' && lemmaMatchesRequested(reqItem, afterItem);
            });
        });
    }
    function sentenceAffirmativelyComplete(idx, covSentences) {
        return covSentences.some(function(item) {
            return Number(item.sentence_index) === Number(idx) && item.state === 'complete';
        });
    }
    function sameCoordLemmaCount(reqItem, covLemmas) {
        return covLemmas.filter(function(item) {
            return Number(item.sentence_idx) === Number(reqItem.sentence_idx) &&
                Number(item.token_order) === Number(reqItem.token_order);
        }).length;
    }
    function lemmaAffirmativelyComplete(reqItem, covLemmas) {
        var reqLem = updateLemmaText(reqItem);
        return covLemmas.some(function(item) {
            if (Number(item.sentence_idx) !== Number(reqItem.sentence_idx)) return false;
            if (Number(item.token_order) !== Number(reqItem.token_order)) return false;
            if (item.state !== 'complete') return false;
            var covLem = updateLemmaText(item);
            if (reqLem) return covLem === reqLem;
            return !covLem && sameCoordLemmaCount(reqItem, covLemmas) === 1;
        });
    }
    function allRequestedAffirmativelyCovered(requested, cov) {
        var textOk = requested.textIndices.every(function(idx) {
            return sentenceAffirmativelyComplete(idx, cov.sentences);
        });
        var lemmasOk = requested.lemmas.every(function(item) {
            return lemmaAffirmativelyComplete(item, cov.lemmas);
        });
        return textOk && lemmasOk;
    }
    function invalidResolution(reason) {
        return {valid: false, unresolved: true, reason: reason};
    }
    function validateResolutionInputs(afterPayload, origin, minRevision) {
        if (!afterPayload || !afterPayload.unresolved_work) {
            return invalidResolution('Committed verification evidence is unavailable');
        }
        try {
            validateWorkEvidence(afterPayload.unresolved_work);
        } catch (err) {
            return invalidResolution(err.message || 'Malformed committed verification evidence');
        }
        return validateCoverage(afterPayload.work_coverage, origin, minRevision);
    }
    function requestedIndexIsUnknown(requested, text) {
        var unk = isPlainObject(text.buckets) && Array.isArray(text.buckets.unknown)
            ? text.buckets.unknown.map(Number)
            : (text.state === 'unknown' ? text.sentence_indices.map(Number) : []);
        return requested.textIndices.some(function(idx) { return unk.indexOf(Number(idx)) !== -1; });
    }
    function textResolutionUncertain(requested, afterWork) {
        if (!requested.textIndices.length) return false;
        var state = afterWork.text.state;
        if (state === 'pending') return true;
        if (state === 'unknown' && !afterWork.text.sentence_indices.length) return true;
        return requestedIndexIsUnknown(requested, afterWork.text);
    }
    function lemmaResolutionUncertain(requested, afterWork) {
        return requested.lemmas.some(function(reqItem) {
            return afterWork.lemmas.some(function(afterItem) {
                var uncertain = afterItem.state === 'unknown' || afterItem.state === 'pending';
                return uncertain && lemmaMatchesRequested(reqItem, afterItem);
            });
        });
    }
    function hasSettlementConflict(afterWork, check) {
        return hasSentenceCoverageConflict(afterWork.text, check.sentMap, check.truncated) ||
            hasLemmaCoverageConflict(
                afterWork.lemmas, check.lemMap, check.coordLemmas, check.truncated, isSessionPending(afterWork.text)
            );
    }
    function hasAnyUnresolvedTarget(requested, afterWork) {
        return unresolvedTextRemains(requested, afterWork) || unresolvedLemmasRemain(requested, afterWork);
    }
    function validateWorkResolutionMessage(requested, afterWork) {
        return hasAnyUnresolvedTarget(requested, afterWork)
            ? 'unresolved work remains: committed coverage disagrees with unresolved buckets'
            : 'Committed coverage disagrees with unresolved work';
    }
    function resolveMinRevision(requested, minRevision) {
        return minRevision !== undefined ? minRevision : requested.revision;
    }
    function seedInitialMinRevision(item, data, work) {
        var cov = data ? data.work_coverage : undefined;
        if (isPlainObject(cov) && cov.available === true && work.revision !== undefined) {
            item.minRevision = work.revision;
        }
    }
    function advanceMinRevision(item, data) {
        var cov = data ? data.work_coverage : undefined;
        if (!isPlainObject(cov) || !strictCovRevision(cov.revision)) return;
        var rev = Number(cov.revision);
        if (item.minRevision === undefined || rev > item.minRevision) item.minRevision = rev;
    }
    function checkCommittedResolution(requested, afterPayload, origin, minRevision) {
        var check = validateResolutionInputs(afterPayload, origin, resolveMinRevision(requested, minRevision));
        if (!check.valid) return invalidResolution(check.reason);
        var afterWork = afterPayload.unresolved_work;
        if (textResolutionUncertain(requested, afterWork) || lemmaResolutionUncertain(requested, afterWork)) {
            return invalidResolution('Committed verification evidence is unknown or pending');
        }
        if (hasSettlementConflict(afterWork, check)) {
            return invalidResolution(validateWorkResolutionMessage(requested, afterWork));
        }
        if (hasAnyUnresolvedTarget(requested, afterWork)) {
            return {valid: true, unresolved: true, reason: 'unresolved work remains'};
        }
        if (!allRequestedAffirmativelyCovered(requested, afterPayload.work_coverage)) {
            return invalidResolution('Requested targets were not affirmatively verified in committed coverage');
        }
        return {valid: true, unresolved: false, reason: ''};
    }
    function outcomeLabel(outcome) {
        var prefix = outcome.kind === 'text' ? 'Text' : 'Words';
        if (outcome.status === 'succeeded') return prefix + ' saved';
        var labels = {
            skipped: ['recovery skipped: ', ' skipped'],
            refused: ['recovery refused: ', ' refused'],
            saved_view_failed: [prefix + ' saved; view refresh required: ', ''],
            unknown: ['outcome unknown: ', ' uncertain']
        };
        var spec = labels[outcome.status] || ['recovery failed: ', ' failed'];
        return spec[0] + (outcome.message || (prefix + spec[1]));
    }
    function composeRecoveryMessage(outcomes, resolution) {
        var parts = outcomes.map(outcomeLabel);
        if (resolution && resolution.reason) parts.push(resolution.reason);
        return 'View refreshed; ' + parts.join('; ');
    }
    function isReadbackUnknown(error) {
        return !!(error && (error.unknown === true || error.message === 'Session status request timed out'));
    }
    function classifyReadErrorSettlement(outcomes, readOutcome) {
        var hasUnknownCmd = outcomes.some(function(o) { return o.status === 'unknown'; });
        var unk = hasUnknownCmd || isReadbackUnknown(readOutcome.error);
        var base = unk ? 'Update outcome unknown; server work may still be active: ' : 'View refreshed; recovery failed: ';
        return {phase: unk ? 'unknown' : 'failed', message: base + readOutcome.errorText, toastKind: 'error'};
    }
    function classifyCommittedPhase(outcomes, resolution) {
        var allSucceeded = outcomes.every(function(o) { return o.status === 'succeeded'; });
        if (allSucceeded && !resolution.unresolved) return {phase: 'succeeded', message: 'Session updated', toastKind: 'success'};
        if (outcomes.every(function(o) { return o.status === 'skipped'; })) {
            return {phase: 'skipped', message: composeRecoveryMessage(outcomes, resolution), toastKind: 'warning'};
        }
        if (outcomes.every(function(o) { return o.status === 'refused'; })) {
            return {phase: 'refused', message: composeRecoveryMessage(outcomes, resolution), toastKind: 'warning'};
        }
        if (outcomes.some(function(o) { return o.status === 'succeeded'; })) {
            return {phase: 'partial', message: composeRecoveryMessage(outcomes, resolution), toastKind: 'error'};
        }
        return {phase: 'failed', message: composeRecoveryMessage(outcomes, resolution), toastKind: 'error'};
    }
    function allCommandsCommitted(outcomes) {
        return outcomes.length > 0 && outcomes.every(function(o) {
            return o.status === 'succeeded' || o.status === 'saved_view_failed';
        });
    }
    function appendProjectionEvidence(settled, readOutcome) {
        if (!readOutcome.applyError) return settled;
        return {
            phase: settled.phase,
            message: settled.message + '; view projection failed: ' + readOutcome.applyErrorText,
            toastKind: 'error'
        };
    }
    function isSavedProjectionFailure(outcomes, resolution, readOutcome) {
        if (!allCommandsCommitted(outcomes) || resolution.unresolved) return false;
        return Boolean(readOutcome.applyError) || outcomes.some(function(o) { return o.status === 'saved_view_failed'; });
    }
    function evaluateRecoverySettlement(outcomes, requested, readOutcome, origin, minRevision) {
        if (readOutcome.error) return classifyReadErrorSettlement(outcomes, readOutcome);
        var hasUnknownCmd = outcomes.some(function(o) { return o.status === 'unknown'; });
        var resolution = checkCommittedResolution(requested, readOutcome.payload, origin, minRevision);
        if (hasUnknownCmd || !resolution.valid) {
            var unkBase = {phase: 'unknown', message: 'Update outcome unknown; ' + composeRecoveryMessage(outcomes, resolution), toastKind: 'error'};
            return appendProjectionEvidence(unkBase, readOutcome);
        }
        if (isSavedProjectionFailure(outcomes, resolution, readOutcome)) {
            var reason = readOutcome.applyErrorText || composeRecoveryMessage(outcomes, resolution);
            return {phase: 'saved_view_failed', message: 'Update saved; view projection failed: ' + reason, toastKind: 'error'};
        }
        return appendProjectionEvidence(classifyCommittedPhase(outcomes, resolution), readOutcome);
    }
    function noMutationOutcome(work) {
        if (work.observed === 'pending') {
            return {phase: 'refreshed', message: 'View refreshed; server work is still pending.', toastKind: 'info'};
        }
        if (work.observed === 'unknown') {
            return {phase: 'refreshed', message: 'View refreshed; translation status is unknown.', toastKind: 'info'};
        }
        return {phase: 'succeeded', message: 'Session updated', toastKind: 'success'};
    }
    function create(options) {
        var request = null, sequence = 0, refreshSequence = 0;
        function active(item) { return request === item && options.current(item.origin); }
        function publish(item, phase, message) {
            item.state = transition(item.state, phase, message);
            if (active(item)) options.project(item.state);
        }
        function applyView(data) {
            var applied = options.apply(data);
            if (applied === false) throw new Error('View projection was ignored');
        }
        function isRetryableStaleRead(item, err, retriesLeft) {
            return retriesLeft > 0 && Boolean(err && err.name === 'StaleStatusRead') && active(item);
        }
        function read(item, readOpts, retriesLeft) {
            var left = retriesLeft === undefined ? 1 : retriesLeft;
            return options.read(item.origin, readOpts || {committed: true, fresh: true}).then(function(response) {
                if (!active(item)) throw new Error('Inactive Update origin');
                var data = view(response, item.origin.session);
                var work = recoveryPlan(data, item.origin);
                seedInitialMinRevision(item, data, work);
                applyView(data);
                return work;
            }, function(err) {
                if (isRetryableStaleRead(item, err, left)) return read(item, readOpts, left - 1);
                throw err;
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
        function safeApplyAfter(item, data) {
            try {
                applyView(data);
                return {payload: data, error: null, errorText: '', applyError: null, applyErrorText: ''};
            } catch (applyErr) {
                return {payload: data, error: null, errorText: '', applyError: applyErr, applyErrorText: options.error(applyErr)};
            }
        }
        function applyCommittedAfter(item, data) {
            var ev = item.recoveryEvidence;
            var resolution = checkCommittedResolution(ev.requested, data, item.origin, item.minRevision);
            if (!resolution.valid) {
                return {payload: data, error: null, errorText: '', applyError: null, applyErrorText: ''};
            }
            if (!resolution.unresolved) advanceMinRevision(item, data);
            return safeApplyAfter(item, data);
        }
        function readCommittedAfter(item, retriesLeft) {
            var left = retriesLeft === undefined ? 1 : retriesLeft;
            return options.read(item.origin, {committed: true, fresh: true}).then(function(response) {
                if (!active(item)) throw new Error('Inactive Update origin');
                return applyCommittedAfter(item, view(response, item.origin.session));
            }, function(err) {
                if (isRetryableStaleRead(item, err, left)) return readCommittedAfter(item, left - 1);
                return {payload: null, error: err, errorText: options.error(err), applyError: null, applyErrorText: ''};
            });
        }
        function recover(item, work) {
            if (!work.text && !work.lemmas.length) return Promise.resolve(noMutationOutcome(work));
            publish(item, 'recovering', 'View refreshed; recovery pending.');
            return dispatchCommands(item, work).then(function(outcomes) {
                if (!active(item)) throw new Error('Inactive Update origin');
                item.recoveryEvidence = {requested: work, outcomes: outcomes};
                return readCommittedAfter(item).then(function(readOutcome) {
                    return evaluateRecoverySettlement(outcomes, work, readOutcome, item.origin, item.minRevision);
                });
            });
        }
        function failurePrefix(phase) {
            if (phase === 'saving') return 'Update stopped because Save failed: ';
            if (phase === 'recovering') return 'View refreshed; recovery failed: ';
            return 'Update failed: ';
        }
        function failure(item, error) {
            if (!active(item)) return;
            var unknown = item.state.phase !== 'saving' && isReadbackUnknown(error);
            var phase = unknown ? 'unknown' : 'failed';
            var prefix = unknown ? 'Update outcome unknown; server work may still be active: ' : failurePrefix(item.state.phase);
            publish(item, phase, prefix + options.error(error));
            options.notify(item.state.message, 'error');
        }
        function locked() {
            if (!request || !active(request)) return false;
            return busy(request.state) || request.state.phase === 'unknown' || request.state.phase === 'saved_view_failed';
        }
        function submit() {
            if (locked()) {
                options.project(request.state);
                return request.promise;
            }
            var item = {origin: options.origin(), id: ++sequence, state: {phase: 'saving', message: 'Updating...'}, minRevision: undefined};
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
        function canUpgradeSavedViewFailure(origin, freshData) {
            if (!request || !active(request) || request.state.phase !== 'saved_view_failed') return false;
            var ev = request.recoveryEvidence;
            if (!ev || !allCommandsCommitted(ev.outcomes)) return false;
            var resolution = checkCommittedResolution(ev.requested, freshData, origin, request.minRevision);
            return resolution.valid && !resolution.unresolved;
        }
        function activeFlooredRequest() {
            if (!request || !active(request)) return null;
            if (request.state.phase === 'saved_view_failed' || request.minRevision !== undefined) return request;
            return null;
        }
        function gateRefreshProjection(origin, freshData) {
            var floored = activeFlooredRequest();
            if (floored) {
                var check = validateCoverageHeader(freshData.work_coverage, origin, floored.minRevision);
                if (!check.valid) throw new Error(check.reason);
            } else if (freshData.work_coverage !== undefined) {
                assertInitialCovHeader(freshData.work_coverage, origin);
            }
            if (canUpgradeSavedViewFailure(origin, freshData)) advanceMinRevision(request, freshData);
        }
        function applyRefreshResponse(origin, startSeq, myRefreshSeq, response) {
            if (!response || isRefreshStale(origin, startSeq, myRefreshSeq)) return;
            var freshData = view(response, origin.session);
            gateRefreshProjection(origin, freshData);
            applyView(freshData);
            if (isRefreshStale(origin, startSeq, myRefreshSeq)) return;
            finishRefresh(origin, freshData);
        }
        function finishRefresh(origin, freshData) {
            if (canUpgradeSavedViewFailure(origin, freshData)) {
                publish(request, 'succeeded', 'View refreshed; saved updates applied.');
                options.notify('View refreshed; saved updates applied.', 'info');
                return;
            }
            options.notify('View refreshed; recovery status is unchanged.', 'info');
        }
        function isRefreshBlocked() {
            return Boolean(request && active(request) && busy(request.state));
        }
        function isRefreshStale(origin, startSeq, myRefreshSeq) {
            return !options.current(origin) || isRefreshBlocked() || sequence !== startSeq || refreshSequence !== myRefreshSeq;
        }
        function readRefresh(origin, startSeq, myRefreshSeq, retriesLeft) {
            return options.read(origin, {committed: true, fresh: true}).catch(function(err) {
                if (retriesLeft > 0 && Boolean(err && err.name === 'StaleStatusRead') && !isRefreshStale(origin, startSeq, myRefreshSeq)) {
                    return readRefresh(origin, startSeq, myRefreshSeq, retriesLeft - 1);
                }
                throw err;
            });
        }
        function refresh() {
            if (isRefreshBlocked()) return request.promise;
            var origin = options.origin();
            var startSeq = sequence;
            var myRefreshSeq = ++refreshSequence;
            return Promise.resolve().then(options.save).then(function() {
                if (isRefreshStale(origin, startSeq, myRefreshSeq)) return null;
                return readRefresh(origin, startSeq, myRefreshSeq, 1);
            }).then(function(response) {
                applyRefreshResponse(origin, startSeq, myRefreshSeq, response);
            }).catch(function(error) {
                if (isRefreshStale(origin, startSeq, myRefreshSeq)) return;
                options.notify('View refresh failed: ' + options.error(error), 'error');
            });
        }
        return {submit: submit, refresh: refresh, snapshot: function() { return request && request.state; }};
    }
    window.UpdateOperation = {create: create, busy: busy, view: view, targets: targets, transition: transition,
        evaluateRecoverySettlement: evaluateRecoverySettlement, updateLemmaKey: updateLemmaKey};
})();
