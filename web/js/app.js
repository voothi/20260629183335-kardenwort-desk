
(function() {
    function workspaceCommandsReady() {
        if (window.__CONFIG__ && window.__CONFIG__.read_only_preview) return false;
        return !window.WorkspacePresentation || window.WorkspacePresentation.isReady();
    }
    window.reserveTextRegions = function() {
        ['source-container', 'translation-container'].forEach(function(id) {
            var element = document.getElementById(id);
            if (element) element.style.removeProperty('--kw-text-region-size');
        });
    };
    window.AppState = window.AppState || {rows: {}, selectedOccurrences: {}, overviewSelections: {}, activeTokenSelections: []};
    window.AppState.rows = window.AppState.rows || {};
    window.AppState.selectedOccurrences = window.AppState.selectedOccurrences || {};
    window.AppState.overviewSelections = window.AppState.overviewSelections || {};

    /** @param {unknown} str */
    function escapeHtml(str) {
        if (!str) return '';
        return String(str)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }
    window.escapeHtml = escapeHtml;

    function isStoredTranslationFailure(val) {
        if (typeof window.isStoredTranslationFailure !== 'function') {
            throw new Error('Required canonical isStoredTranslationFailure helper is unavailable');
        }
        return window.isStoredTranslationFailure(val);
    }

    function isUnfinishedTranslationValue(val) {
        if (typeof window.isUnfinishedTranslationValue !== 'function') {
            throw new Error('Required canonical isUnfinishedTranslationValue helper is unavailable');
        }
        return window.isUnfinishedTranslationValue(val);
    }

    function sanitizeHttpErrorMessage(res, rawText, fallback) {
        var statusPart = res && res.status ? ('HTTP ' + res.status + (res.statusText ? ' ' + res.statusText : '')) : '';
        return statusPart || fallback || 'Server error';
    }

    function readJsonResponse(res, fallback) {
        if (!res) return Promise.resolve({ ok: false, status: 0, data: { ok: false, message: fallback || 'Network error' } });
        if (typeof res.json === 'function') {
            var clone = typeof res.clone === 'function' ? res.clone() : null;
            return res.json().then(function(data) {
                return { ok: Boolean(res.ok), status: res.status || 0, data: data || {} };
            }, function() {
                if (clone && typeof clone.text === 'function') {
                    return clone.text().then(function(text) {
                        var trimmed = String(text || '').trim();
                        if (!trimmed && res.ok) {
                            return { ok: true, status: res.status || 0, data: { ok: true, message: sanitizeHttpErrorMessage(res, '', fallback) } };
                        }
                        return { ok: false, status: res.status || 0, nonJson: true, data: { ok: false, message: sanitizeHttpErrorMessage(res, trimmed, fallback) } };
                    }, function() {
                        return { ok: false, status: res.status || 0, nonJson: true, data: { ok: false, message: sanitizeHttpErrorMessage(res, '', fallback) } };
                    });
                }
                return { ok: false, status: res.status || 0, nonJson: true, data: { ok: false, message: sanitizeHttpErrorMessage(res, '', fallback) } };
            });
        }
        if (typeof res.text === 'function') {
            return res.text().then(function(text) {
                var trimmed = String(text || '').trim();
                if (!trimmed) {
                    return { ok: Boolean(res.ok), status: res.status || 0, data: { ok: Boolean(res.ok), message: sanitizeHttpErrorMessage(res, '', fallback) } };
                }
                try {
                    return { ok: Boolean(res.ok), status: res.status || 0, data: JSON.parse(trimmed) };
                } catch (e) {
                    return { ok: false, status: res.status || 0, nonJson: true, data: { ok: false, message: sanitizeHttpErrorMessage(res, trimmed, fallback) } };
                }
            }, function() {
                return { ok: false, status: res.status || 0, data: { ok: false, message: sanitizeHttpErrorMessage(res, '', fallback) } };
            });
        }
        return Promise.resolve({ ok: Boolean(res.ok), status: res.status || 0, data: {} });
    }

    var lastHydratedSignature = null;
    var pendingHydrationError = null;

    var SERVER_URL = window.location.origin || '';
    var SESSION_ZID = '';
    var API_TOKEN = '';
    var LANGUAGE = '';
    var TARGET_LANG = '';
    var FINGERPRINT = '';
    var SERVER_ENABLED = false;
    var IS_OFFLINE = false;

    function readRawScriptText(elId) {
        if (typeof document === 'undefined' || !document.getElementById) return '';
        var el = document.getElementById(elId);
        return el ? (el.textContent || '').trim() : '';
    }

    function throwMalformedJsonError(elId, label, err) {
        console.error('[Bootstrap] Error parsing #' + elId + ' JSON:', err);
        var msg = (err && err.message) ? err.message : String(err);
        throw new Error('Malformed ' + label + ' JSON: ' + msg);
    }

    /** Lookup host mode flag read from the bootstrap JSON island. */
    function readJsonScriptLookupFlag(elId, label) {
        var raw = readRawScriptText(elId);
        if (!raw || raw === '{}') return false;
        try {
            var parsed = JSON.parse(raw);
            return Boolean(parsed && parsed.is_lookup);
        } catch (err) {
            throwMalformedJsonError(elId, label, err);
        }
    }

    function isLookupMode() {
        var state = window.AppState;
        if (state && typeof state.is_lookup === 'boolean') return state.is_lookup;
        if (state && state.bootstrap && state.bootstrap.is_lookup) return true;
        return readJsonScriptLookupFlag('kardenwort-bootstrap', '#kardenwort-bootstrap') ||
            readJsonScriptLookupFlag('session-data', '#session-data');
    }
    window.isLookupMode = isLookupMode;

    function isServerDisabled() {
        return isLookupMode() && !SERVER_ENABLED;
    }
    window.isServerDisabled = isServerDisabled;

    function isGlobalCardUpdate(payload) {
        return Boolean(payload && (payload.sentences || ['translating', 'finished'].indexOf(payload.stage) !== -1 ||
            payload.is_finished || payload.is_global || payload.all_sentences));
    }

    function isLegacyTokenDelta(delta) {
        return delta && delta.token_order !== undefined && !(Number(delta.sentence_idx) > 0) && delta.row_id === undefined;
    }

    function acceptsLegacyCard(card, activeSentence, globalUpdate) {
        return Number(card.sentence_idx) > 0 &&
            (globalUpdate || activeSentence === null || activeSentence === '0' || String(card.sentence_idx) === activeSentence);
    }

    function matchesLegacyRowId(candidate, word) {
        return candidate.id === String(word.row_id) && (!candidate.delta.lemma ||
            String(candidate.delta.lemma).trim().toLowerCase() === String(word.lemma || '').trim().toLowerCase());
    }

    function collectLegacyCardMatches(card, legacy, matches, rowMatches) {
        (card.words || []).forEach(function(word) {
            var token = String(word.token_order);
            if (!Object.prototype.hasOwnProperty.call(legacy, token)) return;
            if (legacy[token].length !== 1) return;
            if (!matches[token]) matches[token] = {};
            var key = String(card.sentence_idx) + ':' + String(word.row_id);
            var identity = {
                row_id: word.row_id, sentence_idx: card.sentence_idx
            };
            matches[token][key] = identity;
            if (matchesLegacyRowId(legacy[token][0], word)) {
                if (!rowMatches[token]) rowMatches[token] = {};
                rowMatches[token][key] = identity;
            }
        });
    }

    function recordOccurrenceCandidate(map, key, id, lemma) {
        var strId = String(id);
        var normLemma = String(lemma || '').trim().toLowerCase();
        if (!Object.prototype.hasOwnProperty.call(map, key)) map[key] = [];
        var list = map[key];
        for (var i = 0; i < list.length; i++) {
            if (list[i].id === strId) return;
        }
        list.push({ id: strId, lemma: normLemma });
    }

    function occurrenceRowIds(cards) {
        var result = {};
        cards.forEach(function(card) {
            if (!(Number(card.sentence_idx) > 0)) return;
            (card.words || []).forEach(function(word) {
                var key = String(card.sentence_idx) + ':' + String(word.token_order);
                recordOccurrenceCandidate(result, key, word.row_id, word.lemma);
            });
        });
        return result;
    }

    function domOccurrenceRowIds() {
        var result = {};
        if (typeof document === 'undefined' || !document.querySelectorAll) return result;
        var trs = document.querySelectorAll('#lemma-table tbody tr[data-row-id]');
        Array.prototype.forEach.call(trs, function(tr) {
            var sIdx = tr.getAttribute('data-sentence-idx');
            var tOrd = tr.getAttribute('data-token-order');
            var rId = tr.getAttribute('data-row-id');
            if (Number(sIdx) > 0 && tOrd !== null && tOrd !== '' && rId !== null && rId !== '') {
                var lemCell = tr.querySelector('td.col-lemma, td[data-col="WordSource"]');
                var lemText = lemCell ? lemCell.textContent : '';
                recordOccurrenceCandidate(result, String(sIdx) + ':' + String(tOrd), rId, lemText);
            }
        });
        return result;
    }

    function resolveDeltaIdentityMap(cards, fallbackIdentities) {
        if (cards && cards.length) return occurrenceRowIds(cards);
        return fallbackIdentities || {};
    }

    function candidateMatchesDeltaId(candidates, candidateId) {
        if (candidateId === undefined || candidateId === null || String(candidateId) === '') return null;
        var strId = String(candidateId);
        for (var i = 0; i < candidates.length; i++) {
            if (candidates[i].id === strId) return strId;
        }
        return null;
    }

    function resolveOccurrenceDeltaTarget(candidates, id, delta, coordKey) {
        if (!Array.isArray(candidates) || !candidates.length) return String(id);
        if (candidates.length === 1) return candidates[0].id;
        var explicitId = delta && delta.row_id;
        var matchedId = candidateMatchesDeltaId(candidates, explicitId) || candidateMatchesDeltaId(candidates, id);
        if (matchedId !== null) return matchedId;
        var rawLemma = delta ? (delta.target_lemma || delta.lemma) : '';
        var deltaLemma = rawLemma ? String(rawLemma).trim().toLowerCase() : '';
        if (deltaLemma) {
            var byLemma = candidates.filter(function(c) { return c.lemma === deltaLemma; });
            if (byLemma.length === 1) return byLemma[0].id;
        }
        var keyLabel = coordKey || ((delta && delta.sentence_idx !== undefined && delta.token_order !== undefined)
            ? (String(delta.sentence_idx) + ':' + String(delta.token_order))
            : String(id));
        throw new Error('Ambiguous occurrence delta for shared coordinate: ' + keyLabel);
    }
    window.resolveOccurrenceDeltaTarget = resolveOccurrenceDeltaTarget;

    function normalizeOccurrenceRowDeltas(rows, cards, fallbackIdentities) {
        var identities = resolveDeltaIdentityMap(cards, fallbackIdentities);
        var result = {};
        Object.keys(rows).forEach(function(id) {
            var delta = rows[id];
            if (Number(delta.sentence_idx) > 0 && delta.token_order !== undefined) {
                var key = String(delta.sentence_idx) + ':' + String(delta.token_order);
                var target = resolveOccurrenceDeltaTarget(identities[key], id, delta, key);
                if (Object.prototype.hasOwnProperty.call(result, target)) throw new Error('Duplicate occurrence projection: ' + key);
                result[target] = Object.assign({}, delta, {row_id: target});
            } else result[id] = delta;
        });
        return result;
    }

    /** Keep document-order precedence for duplicate and grouped row identities. */
    function firstProjectionRow(index, key, row) {
        if (!Object.prototype.hasOwnProperty.call(index, key)) index[key] = row;
    }

    function pushProjectionRow(index, key, row) {
        if (!Object.prototype.hasOwnProperty.call(index, key)) index[key] = [];
        index[key].push(row);
    }

    function matchProjectionRowByLemma(rows, lemma) {
        var norm = lemma ? String(lemma).trim().toLowerCase() : '';
        if (!norm || !Array.isArray(rows)) return null;
        var matches = rows.filter(function(tr) {
            var cell = tr.querySelector('td.col-lemma, td[data-col="WordSource"]');
            var orig = cell ? String(cell.getAttribute('data-orig-text') || '').trim().toLowerCase() : '';
            var cellText = orig || (cell ? String(cell.textContent || '').trim().toLowerCase() : '');
            return cellText === norm;
        });
        return matches.length === 1 ? matches[0] : null;
    }

    /** Build one ephemeral DOM index for an incoming projection, never across rebinds. */
    function indexProjectionRows() {
        var index = {byRow: Object.create(null), byToken: Object.create(null),
            byOccurrence: Object.create(null), byComposite: Object.create(null), byGroup: Object.create(null)};
        var rows = document.querySelectorAll('tr[data-row-id], tr[data-token-order], tr[data-all-row-ids]');
        Array.prototype.forEach.call(rows, function(row) {
            var id = row.getAttribute('data-row-id');
            if (id !== null) firstProjectionRow(index.byRow, id, row);
            var token = row.getAttribute('data-token-order');
            if (token !== null) {
                firstProjectionRow(index.byToken, token, row);
                var sentence = row.getAttribute('data-sentence-idx');
                if (sentence !== null) {
                    pushProjectionRow(index.byOccurrence, JSON.stringify([sentence, token]), row);
                    if (id !== null) firstProjectionRow(index.byComposite, JSON.stringify([sentence, token, id]), row);
                }
            }
            var grouped = row.getAttribute('data-all-row-ids');
            if (grouped !== null) grouped.split(',').forEach(function(value) {
                firstProjectionRow(index.byGroup, value.trim(), row);
            });
        });
        return index;
    }

    /** @param {Record<string, any>} index @param {number|string} rowId @param {VocabularyRow} data */
    function resolveProjectionRow(index, rowId, data) {
        var resolvedId = (data && data.row_id != null && String(data.row_id) !== '') ? String(data.row_id) : (rowId != null && String(rowId) !== '' ? String(rowId) : null);
        var row = null;
        if (data.token_order != null && String(data.token_order) !== '') {
            var token = String(data.token_order);
            if (data.sentence_idx == null) {
                var byIdRow = resolvedId !== null ? index.byRow[resolvedId] : null;
                row = (byIdRow && byIdRow.getAttribute('data-token-order') === token) ? byIdRow : index.byToken[token];
            } else {
                var sent = String(data.sentence_idx);
                row = resolvedId !== null ? (index.byComposite[JSON.stringify([sent, token, resolvedId])] || null) : null;
                if (!row) {
                    var occRows = index.byOccurrence[JSON.stringify([sent, token])];
                    if (occRows && occRows.length === 1) row = occRows[0];
                    else if (occRows && occRows.length > 1) row = matchProjectionRowByLemma(occRows, data.target_lemma || data.lemma);
                }
            }
        }
        return row || (resolvedId !== null ? index.byRow[resolvedId] : null) || index.byRow[String(rowId)] || index.byGroup[String(rowId)] || null;
    }

    function normalizeLegacyRowDeltas(rows, payload) {
        var tabs = window.WorkspaceTabs;
        var cards = tabs && tabs.getCards ? tabs.getCards() : [];
        var domIds = !cards.length ? domOccurrenceRowIds() : null;
        if (!cards.length && (!domIds || !Object.keys(domIds).length)) return rows;
        rows = normalizeOccurrenceRowDeltas(rows, cards, domIds);
        if (!cards.length) return rows;
        var active = tabs.getActiveCard ? tabs.getActiveCard() : null;
        var activeSentence = active && active.sentence_idx !== undefined ? String(active.sentence_idx) : null;
        var legacy = {}, matches = {}, rowMatches = {}, result = {};
        Object.keys(rows).forEach(function(id) {
            var delta = rows[id];
            if (isLegacyTokenDelta(delta)) {
                var token = String(delta.token_order);
                if (!legacy[token]) legacy[token] = [];
                legacy[token].push({id: id, delta: delta});
            } else result[id] = delta;
        });
        cards.forEach(function(card) {
            if (acceptsLegacyCard(card, activeSentence, isGlobalCardUpdate(payload))) {
                collectLegacyCardMatches(card, legacy, matches, rowMatches);
            }
        });
        Object.keys(legacy).forEach(function(token) {
            var candidates = rowMatches[token] || matches[token] || {};
            var identities = Object.keys(candidates);
            if (identities.length !== 1 || legacy[token].length !== 1) return;
            var identity = candidates[identities[0]];
            result[String(identity.row_id)] = Object.assign({}, legacy[token][0].delta, identity);
        });
        return result;
    }

    /** @param {HTMLElement} row @returns {OccurrenceTarget[]} */
    function getLookupRowTargets(row) {
        var targets = JSON.parse((row && row.getAttribute('data-occurrence-targets')) || '[]');
        if (!Array.isArray(targets) || !targets.every(function(target) {
            return target && /^[0-9]+$/.test(String(target.sentence_idx)) && Number(target.sentence_idx) > 0 && /^[0-9]+$/.test(String(target.token_order));
        })) throw new Error('Invalid lookup occurrence manifest');
        return targets;
    }

    function getLookupEditTarget(row) {
        var targets = getLookupRowTargets(row);
        if (targets.length === 1) return targets[0];
        var selections = (window.AppState && window.AppState.activeTokenSelections) || [];
        var selected = targets.filter(function(target) {
            return selections.some(function(selection) {
                return Number(selection.sentence_idx) === target.sentence_idx && Number(selection.token_order) === target.token_order;
            });
        });
        return selected.length === 1 ? selected[0] : null;
    }

    function isLookupOccurrenceEdit(row, target) {
        return isLookupMode() && target && target.closest && target.closest('td.editable') &&
            getLookupRowTargets(row).length > 1 && getLookupEditTarget(row);
    }

    /** @param {string} path @returns {string} */
    function resolveBackendUrl(path) {
        if (!path) return '';
        if (/^https?:\/\//i.test(path)) return path;
        var cleanPath = path.charAt(0) === '/' ? path : '/' + path;
        var base = (SERVER_URL || '').replace(/\/+$/, '');
        if (base && base !== 'null' && base.indexOf('about:') !== 0) {
            return base + cleanPath;
        }
        return cleanPath;
    }
    window.resolveBackendUrl = resolveBackendUrl;

    function backendHeaders(headers) {
        var result = Object.assign({}, headers || {});
        var token = window.getApiToken ? window.getApiToken() : API_TOKEN;
        if (token) result['X-API-Token'] = token;
        return result;
    }

    /** @param {string} id @returns {HTMLElement} */
    function requireElement(id) {
        var element = document.getElementById(id);
        if (!element) throw new Error('Required UI element missing: ' + id);
        return element;
    }

    function getSelectedRowIds() {
         var selected = [];
        var seen = {};

        var checkedBoxes = (document.querySelectorAll('.kw-tag-checkbox:checked'));
        checkedBoxes.forEach(function (cb) {
            var rId = cb.getAttribute('data-row-id');
            if (rId !== null && rId !== '') {
                var num = parseInt(String(rId), 10);
                if (!isNaN(num) && !seen[num]) {
                    seen[num] = true;
                    selected.push(num);
                }
            }
        });

        var selectedRows = (document.querySelectorAll('#lemma-table tbody tr.kw-row-selected, #lemma-table tbody tr.selected, #lemma-table tbody tr[data-selected="1"]'));
        selectedRows.forEach(function (row) {
            var rId = row.getAttribute('data-row-id');
            if (rId !== null && rId !== '') {
                var num = parseInt(String(rId), 10);
                if (!isNaN(num) && !seen[num]) {
                    seen[num] = true;
                    selected.push(num);
                }
            }
        });

        if (selected.length === 0 && window.AppState && Array.isArray(window.AppState.selected_ids)) {
            window.AppState.selected_ids.forEach(function (id) {
                var num = parseInt(String(id), 10);
                if (!isNaN(num) && !seen[num]) {
                    seen[num] = true;
                    selected.push(num);
                }
            });
        }

        return selected;
    }
    window.getSelectedRowIds = getSelectedRowIds;
    window.getSelectedRowsArray = getSelectedRowIds;
    window.getSelectedRows = function () {
        return JSON.stringify(getSelectedRowIds());
    };

    /** @param {string} msg @param {boolean} isError */
    function setStatusMessage(msg, isError) {
        var statusEl = document.getElementById('kw-interactive-status');
        if (statusEl) {
            statusEl.textContent = msg;
            statusEl.style.color = isError ? 'var(--status-error, #f85149)' : 'var(--status-success, #3fb950)';
            statusEl.style.display = msg ? 'inline-block' : 'none';
        }
    }

    /** @param {string} status */
    function setSseStatus(status) {
        var el = document.getElementById('sse-status');
        if (!el) return;
        el.className = 'sse-status';
        if (status === 'connected') {
            el.classList.add('connected');
            el.title = 'SSE Connected';
        } else if (status === 'error') {
            el.classList.add('error');
            el.title = 'SSE Error / Disconnected';
        } else {
            el.title = 'SSE Offline';
        }
    }

    window.kwToggleTag = function (checkboxEl, rowId) {
        if (!workspaceCommandsReady()) return;
        var newStatus = checkboxEl.checked;
        var rowEl = checkboxEl.closest ? checkboxEl.closest('tr') : (checkboxEl.parentElement ? checkboxEl.parentElement.parentElement : null);
        var resolvedRowId = (rowEl && rowEl.getAttribute('data-row-id') !== null)
            ? rowEl.getAttribute('data-row-id')
            : (checkboxEl.getAttribute && checkboxEl.getAttribute('data-row-id') !== null
                ? checkboxEl.getAttribute('data-row-id')
                : rowId);
        if (window.toggleRowSelection && window.notifyAHKSelection) {
            window.toggleRowSelection(resolvedRowId, newStatus);
            window.notifyAHKSelection();
            return;
        }
        if (rowEl) {
            if (newStatus) {
                rowEl.classList.add('kw-row-selected');
            } else {
                rowEl.classList.remove('kw-row-selected');
            }
        }
        setStatusMessage('Saving...', false);

        var tokenOrderVal = (rowEl && rowEl.getAttribute('data-token-order') !== null)
            ? rowEl.getAttribute('data-token-order')
            : (checkboxEl.getAttribute && checkboxEl.getAttribute('data-token-order') !== null
                ? checkboxEl.getAttribute('data-token-order')
                : null);
        var sentenceIdxVal = (rowEl && rowEl.getAttribute('data-sentence-idx') !== null)
            ? rowEl.getAttribute('data-sentence-idx')
            : (checkboxEl.getAttribute && checkboxEl.getAttribute('data-sentence-idx') !== null
                ? checkboxEl.getAttribute('data-sentence-idx')
                : null);

        if (tokenOrderVal === null || tokenOrderVal === '' || sentenceIdxVal === null || sentenceIdxVal === '') {
            console.error('[Kardenwort] Missing authoritative sentence or token coordinates on row', resolvedRowId);
            setStatusMessage('Error: Missing row coordinates', true);
            return;
        }

        var parsedRowId = parseInt(String(resolvedRowId), 10);
        var parsedTokenOrder = parseInt(String(tokenOrderVal), 10);
        var parsedSentenceIdx = parseInt(String(sentenceIdxVal), 10);
        if (isNaN(parsedRowId) || isNaN(parsedTokenOrder) || isNaN(parsedSentenceIdx)) {
            console.error('[Kardenwort] Invalid numeric coordinates on row', resolvedRowId);
            setStatusMessage('Error: Missing row coordinates', true);
            return;
        }

        var payload = {
            session_zid: getSessionZid() || SESSION_ZID,
            language: getSessionLang() || LANGUAGE,
            row_id: parsedRowId,
            token_order: parsedTokenOrder,
            sentence_idx: parsedSentenceIdx,
            status: newStatus,
            fingerprint: FINGERPRINT
        };

        fetch(resolveBackendUrl('/api/v1/tag'), {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-API-Token': getApiToken()
            },
            body: JSON.stringify(payload)
        })
        .then(function (res) {
            return readJsonResponse(res, 'Error updating tag').then(function (parsed) {
                var data = parsed.data || {};
                if (parsed.status === 409) {
                    if (data.error_code === 'ROW_STALE') {
                        setStatusMessage('Rows changed, reloading...', true);
                        setTimeout(function () { window.location.reload(); }, 1200);
                    } else if (data.error_code === 'ROW_BUSY') {
                        setStatusMessage('Updating...', false);
                        setTimeout(function () { window.kwToggleTag(checkboxEl, rowId); }, 1000);
                    } else {
                        setStatusMessage('Conflict: ' + (data.message || 'Stale data'), true);
                        checkboxEl.checked = !newStatus;
                        if (rowEl) {
                            if (!newStatus) rowEl.classList.add('kw-row-selected');
                            else rowEl.classList.remove('kw-row-selected');
                        }
                    }
                    return;
                }
                if (!parsed.ok) {
                    setStatusMessage(data.message || 'Error updating tag', true);
                    checkboxEl.checked = !newStatus;
                    if (rowEl) {
                        if (!newStatus) rowEl.classList.add('kw-row-selected');
                        else rowEl.classList.remove('kw-row-selected');
                    }
                    return;
                }
                if (data.data && data.data.fingerprint) {
                    FINGERPRINT = data.data.fingerprint;
                }
                setStatusMessage('Saved', false);
                setTimeout(function () { setStatusMessage('', false); }, 1500);
            });
        })
        .catch(function () {
            IS_OFFLINE = true;
            setStatusMessage('Offline (tag failed)', true);
            checkboxEl.checked = !newStatus;
            if (rowEl) {
                if (!newStatus) rowEl.classList.add('kw-row-selected');
                else rowEl.classList.remove('kw-row-selected');
            }
        });
    };

    function addExportTarget(list, seen, sentenceIdx, tokenOrder) {
        if (!/^[0-9]+$/.test(String(sentenceIdx)) || Number(sentenceIdx) < 1) return;
        if (!/^[0-9]+$/.test(String(tokenOrder))) return;
        var sNum = Number(sentenceIdx), tNum = Number(tokenOrder);
        var key = sNum + ':' + tNum;
        if (seen[key]) return;
        seen[key] = true;
        list.push({ sentence_idx: sNum, token_order: tNum });
    }

    function rowOccurrenceTargets(tr, fallbackEl) {
        if (tr && tr.hasAttribute('data-occurrence-targets')) {
            return getLookupRowTargets(tr);
        }
        var el = tr || fallbackEl;
        if (!el) return [];
        var out = [], seen = {};
        addExportTarget(out, seen, el.getAttribute('data-sentence-idx'), el.getAttribute('data-token-order'));
        return out;
    }

    function collectCheckedExportTargets() {
        var targets = [], seen = {};
        Array.prototype.forEach.call(document.querySelectorAll('.kw-tag-checkbox:checked'), function (cb) {
            var tr = cb.closest ? cb.closest('tr') : (cb.parentElement ? cb.parentElement.parentElement : null);
            rowOccurrenceTargets(tr, cb).forEach(function (t) {
                addExportTarget(targets, seen, t.sentence_idx, t.token_order);
            });
        });
        if (!targets.length) {
            Array.prototype.forEach.call(
                document.querySelectorAll('#lemma-table tbody tr.kw-row-selected, #lemma-table tbody tr.selected, #lemma-table tbody tr[data-selected="1"]'),
                function (tr) {
                    rowOccurrenceTargets(tr, null).forEach(function (t) {
                        addExportTarget(targets, seen, t.sentence_idx, t.token_order);
                    });
                }
            );
        }
        return targets;
    }

    window.kwExportSelected = function () {
        // Preserve the legacy event entry point's void return.
        if (window.submitLookupExport) window.submitLookupExport();
    };

    function getApiToken() {
        if (typeof API_TOKEN !== 'undefined' && API_TOKEN && API_TOKEN !== '__API_TOKEN__') {
            return API_TOKEN;
        }
        if (typeof window.API_TOKEN !== 'undefined' && window.API_TOKEN) {
            return window.API_TOKEN;
        }
        var boot = window.__BOOTSTRAP__ || (window.AppState && window.AppState.bootstrap);
        if (boot) {
            if (boot.session_data && boot.session_data.api_token) return boot.session_data.api_token;
            if (boot.api_token) return boot.api_token;
        }
        return "";
    }
    window.getApiToken = getApiToken;

    function resolveInitSseToken() {
        return getApiToken();
    }

    /** @param {string} sessionZid */
    function initSSE(sessionZid) {
        if (isServerDisabled()) return;
        if (!window.SSEBridge) throw new Error('Required SSE bridge is unavailable');
        return window.SSEBridge.connect(sessionZid, SERVER_URL, resolveInitSseToken());
    }
    window.initSSE = initSSE;

    // Tokenization Helpers
     var sourceSpansArray = [];
     var transSpansArray = [];
    var isMvpIndexBuilt = false;

    window.sourceSpansArray = sourceSpansArray;
    window.transSpansArray = transSpansArray;
    window.mvpBookmarks = window.mvpBookmarks || [];
    window.__selectableTextMode = false;
    window.__persistentSelectableMode = false;

    /** @param {string} text */
    function tokenizeText(text) {
        var rx = /([a-zA-Z0-9'\u00C0-\u024F\u0400-\u04FF\u0500-\u052F\u1E00-\u1EFF]+)/g;
        return text.split(rx);
    }
    window.tokenizeText = tokenizeText;

    function synchronizeOverviewTranslation() {
        if (!window.WorkspaceTabs || !window.WorkspaceTabs.getCards) return;
        var cards = window.WorkspaceTabs.getCards() || [];
        for (var i = 0; i < cards.length; i++) {
            if (cards[i].sentence_idx === 0) {
                cards[i].translated_text = window.AppState.translatedText || '';
                return;
            }
        }
    }

    function activeSentenceTranslation() {
        return window.WorkspaceTabs && window.WorkspaceTabs.getActiveSentenceIdx && window.WorkspaceTabs.getActiveSentenceIdx() > 0;
    }

    function translationPending(container) {
        return container.querySelector('[data-pending="true"], .skeleton-loader') || container.classList.contains('skeleton-loader');
    }

    function translationFailed() {
        return window.AppState.textTranslationFailed || window.AppState.textTranslationStatus === 'failed';
    }

    function translationTerminal(stage) {
        return stage === 'finished' || window.AppState.isFinished || translationFailed();
    }

    function canonicalTranslationHtml(text) {
        if (window.WorkspaceTabs && window.WorkspaceTabs.getTranslationHtml) return window.WorkspaceTabs.getTranslationHtml(text);
        var clean = String(text || '').trim();
        if (clean.indexOf('<div') !== -1 || clean.indexOf('</div') !== -1) {
            if (typeof DOMParser !== 'undefined') {
                var parsed = new DOMParser().parseFromString(clean, 'text/html');
                clean = (parsed && parsed.body && parsed.body.textContent ? parsed.body.textContent : '').trim();
            }
        }
        return escapeHtml(clean);
    }

    function translationReplacementRequested(text, pending, stage) {
        if (text) return true;
        if (!pending && !translationFailed()) return false;
        return translationTerminal(stage);
    }

    function projectGlobalTranslation(container, stage) {
        var text = window.AppState.translatedText;
        if (!translationReplacementRequested(text, translationPending(container), stage)) return false;
        var changed = window.TranslationView.project(canonicalTranslationHtml(text), '0');
        applyTextProvenance(container);
        return changed;
    }

    function stateTextProvenance() {
        var state = window.AppState;
        return state ? (state.textProvenance || state.text_provenance || state.provenance) : null;
    }

    function scriptTextProvenance() {
        var script = document.getElementById('sentence-provenance');
        return script ? (script.textContent || script.innerText || '').trim() : '';
    }

    function liveTextProvenance() {
        if (!window.AppState.translatedText || window.AppState.textTranslationFailed) return '';
        var element = document.getElementById('text-base-provider');
        var provider = element ? (element.textContent || element.innerText || '').trim() : 'google';
        return 'live:' + (provider || 'google');
    }

    function activeCardProvenance() {
        if (!window.WorkspaceTabs || typeof window.WorkspaceTabs.getActiveCard !== 'function') return '';
        var card = window.WorkspaceTabs.getActiveCard();
        return (card && card.sentence_idx > 0 && card.text_provenance) ? String(card.text_provenance).trim() : '';
    }

    function blockProvenances(container) {
        var divs = container.querySelectorAll('div');
        var tagged = [];
        var distinct = {};
        var distinctCount = 0;
        for (var i = 0; i < divs.length; i++) {
            var div = divs[i];
            if (div.getAttribute('data-pending') === 'true' || div.classList.contains('skeleton-loader')) continue;
            var prov = div.getAttribute('data-provenance');
            if (prov) {
                tagged.push({ el: div, prov: prov });
                if (!Object.prototype.hasOwnProperty.call(distinct, prov)) {
                    distinct[prov] = true;
                    distinctCount++;
                }
            }
        }
        return { tagged: tagged, distinctCount: distinctCount };
    }

    function applyBlockProvenance(div, provenance) {
        div.setAttribute('data-provenance', String(provenance));
        var title = formatProvenanceTooltip(provenance);
        if (!title) return;
        div.setAttribute('title', String(title));
        var spans = div.querySelectorAll('span.word');
        for (var i = 0; i < spans.length; i++) {
            spans[i].setAttribute('data-provenance', String(provenance));
            spans[i].setAttribute('title', String(title));
        }
    }

    function applyMixedBlockProvenances(container) {
        var blocks = blockProvenances(container);
        if (blocks.distinctCount <= 1) return false;
        container.removeAttribute('data-provenance');
        container.removeAttribute('title');
        for (var i = 0; i < blocks.tagged.length; i++) {
            applyBlockProvenance(blocks.tagged[i].el, blocks.tagged[i].prov);
        }
        return true;
    }

    function resolveContainerProvenance(container) {
        return activeCardProvenance() || stateTextProvenance() || container.getAttribute('data-provenance') || scriptTextProvenance() || liveTextProvenance();
    }

    function applyTextProvenance(container) {
        if (!container) throw new Error('Missing translation container');
        if (applyMixedBlockProvenances(container)) return;
        var provenance = resolveContainerProvenance(container);
        if (provenance) projectTextProvenance(container, provenance);
    }

    function projectTextProvenance(container, provenance) {
        if (applyMixedBlockProvenances(container)) return;
        container.setAttribute('data-provenance', String(provenance));
        var title = formatProvenanceTooltip(provenance);
        if (!title) return;
        container.setAttribute('title', String(title));
        var words = container.querySelectorAll('span.word, div');
        for (var i = 0; i < words.length; i++) {
            var node = words[i];
            if (node.getAttribute('data-pending') === 'true' || node.classList.contains('skeleton-loader')) continue;
            node.setAttribute('data-provenance', String(provenance));
            node.setAttribute('title', String(title));
        }
    }
    window.applyTextProvenance = applyTextProvenance;

    function isTextRegionNode(node) {
        while (node) {
            if (node.id === 'source-container' || node.id === 'translation-container') return true;
            node = node.parentNode;
        }
        return false;
    }

    function getSourceTokenManifestWords() {
        var list = [];
        var el = typeof document !== 'undefined' ? document.getElementById('token-map') : null;
        var raw = el ? (el.text || el.textContent || el.innerHTML || '').trim() : '';
        if (raw) {
            try {
                var parsed = JSON.parse(raw);
                if (Array.isArray(parsed)) list = parsed;
            } catch (err) {
                console.error('[Kardenwort] Malformed #token-map JSON in tokenizeSource:', err);
                throw err;
            }
        }
        if (list.length === 0 && typeof tokenMap !== 'undefined' && Array.isArray(tokenMap) && tokenMap.length > 0) {
            list = tokenMap;
        }
        return list.filter(function(item) { return item && item.is_word !== false; });
    }

    function buildManifestByLc(words) {
        var byLc = Object.create(null);
        for (var i = 0; i < words.length; i++) {
            var item = words[i];
            var lc = String(item.lower_clean || item.text || '').trim().toLowerCase();
            if (!lc) continue;
            if (!byLc[lc]) byLc[lc] = [];
            byLc[lc].push({ item: item, idx: i, _used: false });
        }
        return byLc;
    }

    function hasPairedBoundVisuals(tm) {
        var boundMap = tm && tm.bound_visual_idxs_by_row;
        if (!boundMap || typeof boundMap !== 'object') return false;
        var rowIds = Array.isArray(tm.row_ids) ? tm.row_ids : [];
        for (var i = 0; i < rowIds.length; i++) {
            var list = boundMap[String(rowIds[i])];
            if (Array.isArray(list) && list.length > 1) return true;
        }
        return false;
    }

    function classifyManifestToken(tm) {
        var explicitCls = tm && tm.highlight_class;
        if (explicitCls === 'highlight-purple' || explicitCls === 'highlight-orange' || explicitCls === 'not-connected') {
            return explicitCls;
        }
        if (!tm || !Array.isArray(tm.row_ids) || tm.row_ids.length === 0) return 'not-connected';
        if (tm.is_paired === true || hasPairedBoundVisuals(tm)) return 'highlight-purple';
        return 'highlight-orange';
    }

    function takePreservedToken(preserved, wordIdx, lc) {
        if (!preserved || !Array.isArray(preserved.list) || preserved.list.length === 0) return null;
        var direct = preserved.list[wordIdx];
        if (direct && !direct._used && direct.lc === lc) {
            direct._used = true;
            return direct;
        }
        var queue = preserved.byLc ? preserved.byLc[lc] : null;
        if (!queue) return null;
        for (var i = 0; i < queue.length; i++) {
            if (!queue[i]._used) {
                queue[i]._used = true;
                return queue[i];
            }
        }
        return null;
    }

    function takeManifestToken(manifestWords, manifestByLc, usedMask, wordIdx, lc) {
        if (!manifestWords.length) return null;
        var direct = manifestWords[wordIdx];
        if (direct && !usedMask[wordIdx]) {
            var directLc = String(direct.lower_clean || direct.text || '').trim().toLowerCase();
            if (directLc === lc) {
                usedMask[wordIdx] = true;
                return direct;
            }
        }
        var queue = manifestByLc[lc];
        if (!queue) return null;
        for (var i = 0; i < queue.length; i++) {
            if (!queue[i]._used && !usedMask[queue[i].idx]) {
                queue[i]._used = true;
                usedMask[queue[i].idx] = true;
                return queue[i].item;
            }
        }
        return null;
    }

    function resolveTokenAttr(prevVal, tmVal, fallback) {
        if (prevVal !== null && prevVal !== undefined && String(prevVal) !== '') return String(prevVal);
        if (tmVal !== null && tmVal !== undefined && String(tmVal) !== '') return String(tmVal);
        return fallback;
    }

    function tokenizeSource(preserved) {
        var sc = document.getElementById('source-container');
        if (!sc) return;
        if ( (sc.querySelector('span.word'))) return;
        var raw = (sc.textContent || '').trim();
        if (!raw) return;
        var manifestWords = getSourceTokenManifestWords();
        var manifestByLc = buildManifestByLc(manifestWords);
        var manifestUsed = {};
        var parts = tokenizeText(raw);
        var html = '';
        var wordIdx = 0;
        for (var k = 0; k < parts.length; k++) {
            var part = parts[k];
            if (!part) continue;
            if (k % 2 === 1) {
                var lc = part.toLowerCase();
                var prev = takePreservedToken(preserved, wordIdx, lc);
                var tm = takeManifestToken(manifestWords, manifestByLc, manifestUsed, wordIdx, lc);
                var hlCls = (prev && prev.cls) || (tm ? classifyManifestToken(tm) : (manifestWords.length > 0 ? 'not-connected' : 'highlight-orange'));
                var wordCls = ['word', hlCls].join(' ');
                var attrWordIdx = resolveTokenAttr(prev && prev.wordIdx, tm && tm.visual_idx, String(wordIdx));
                var tmSentIdx = tm ? (tm.source_sentence_idx != null ? tm.source_sentence_idx : tm.sentence_idx) : null;
                var attrSentIdx = resolveTokenAttr(prev && prev.sentenceIdx, tmSentIdx, '1');
                var attrTokOrd = resolveTokenAttr(prev && prev.tokenOrder, tm && tm.token_order, String(wordIdx));
                var attrCompound = resolveTokenAttr(prev && prev.compoundId, tm && tm.compound_id, '');
                var compoundAttr = attrCompound ? (' data-compound-id="' + escapeHtml(attrCompound) + '"') : '';
                html += '<span' + compoundAttr + ' class="' + wordCls + '" data-word="' + escapeHtml(part) + '" data-word-idx="' + escapeHtml(attrWordIdx) + '" data-order="' + wordIdx + '" data-token-order="' + escapeHtml(attrTokOrd) + '" data-lower-clean="' + escapeHtml(lc) + '" data-line-idx="0" data-sentence-idx="' + escapeHtml(attrSentIdx) + '" data-testid="kw-source-token">' + escapeHtml(part) + '</span>';
                wordIdx++;
            } else {
                html += escapeHtml(part);
            }
        }
        sc.innerHTML = html;
    }
    window.tokenizeSource = tokenizeSource;

    /** @param {string=} text @param {VocabularyRow[]=} words */
    function tokenizeTranslation(text, words) {
        var tc = document.getElementById('translation-container');
        if (!tc) return;
        if ( (tc.querySelector('[data-pending="true"]')) ||  (tc.querySelector('.skeleton-loader')) || tc.classList.contains('skeleton-loader')) {
            return;
        }
        if (typeof text === 'string' && text) {
            tc.textContent = '';
            var tLines = text.replace(/\r/g, '').split('\n');
            if (tLines.length > 1) {
                for (var tl = 0; tl < tLines.length; tl++) {
                    var lineDiv = document.createElement('div');
                    lineDiv.textContent = tLines[tl] || '\u00a0';
                    tc.appendChild(lineDiv);
                }
            } else {
                tc.textContent = text;
            }
        }

        var sc = document.getElementById('source-container');
        var maxSourceSent = 1;
        if (sc) {
            var scChunks = (sc.querySelectorAll('.kw-sentence-chunk, span.word[data-sentence-idx]'));
            for (var scIdx = 0; scIdx < scChunks.length; scIdx++) {
                var sVal = parseInt(String(scChunks[scIdx].getAttribute('data-sentence-idx')), 10);
                if (!isNaN(sVal) && sVal > maxSourceSent) maxSourceSent = sVal;
            }
        }
        if (maxSourceSent === 1 && window.AppState && window.AppState.sentenceCards && window.AppState.sentenceCards.length > 1) {
            maxSourceSent = window.AppState.sentenceCards.length - 1;
        }
        var isSingleChildTab = (tc.getAttribute('data-sentence-idx') && parseInt(String(tc.getAttribute('data-sentence-idx')), 10) > 0);
        var hasMultiSent = (!isSingleChildTab && maxSourceSent > 1);

        var divs = tc.getElementsByTagName('div');
        if (divs.length === 0) {
            var tcSentIdx = tc.getAttribute('data-sentence-idx') || '1';
            var tcLineIdx = tc.getAttribute('data-line-idx') || '0';
            var firstChild = (tc.firstChild);
            if (firstChild && firstChild.nodeType === 1 && firstChild.tagName === 'SPAN' && firstChild.classList && firstChild.classList.contains('word')) {
                var childSpans = tc.getElementsByTagName('span');
                for (var j = 0; j < childSpans.length; j++) {
                    var span = childSpans[j];
                    if (span.classList && span.classList.contains('word')) {
                        if (!span.classList.contains('hl-mvp')) span.classList.add('hl-mvp');
                        if (!span.getAttribute('data-line-idx')) span.setAttribute('data-line-idx', String(tcLineIdx));
                        if (!span.getAttribute('data-sentence-idx')) span.setAttribute('data-sentence-idx', String(tcSentIdx));
                        if (!span.getAttribute('data-word')) span.setAttribute('data-word', String((span.textContent || '').trim()));
                        if (!span.getAttribute('data-order')) span.setAttribute('data-order', String(j));
                        if (!span.getAttribute('data-testid')) span.setAttribute('data-testid', 'kw-translation-token');
                    }
                }
            } else {
                var rawText = tc.textContent || tc.innerText || '';
                var parts = tokenizeText(rawText);
                var html = '';
                var curSent = hasMultiSent ? 1 : (parseInt(String(tcSentIdx), 10) || 1);
                var wordCounter = 0;
                for (var k = 0; k < parts.length; k++) {
                    var part = parts[k];
                    if (!part) continue;
                    if (k % 2 === 1) {
                        var lc = part.toLowerCase();
                        html += '<span class="word hl-mvp" data-word="' + escapeHtml(part) + '" data-order="' + wordCounter + '" data-lower-clean="' + escapeHtml(lc) + '" data-line-idx="' + escapeHtml(tcLineIdx) + '" data-sentence-idx="' + curSent + '" data-testid="kw-translation-token">' + escapeHtml(part) + '</span>';
                        wordCounter++;
                    } else {
                        if (hasMultiSent && (/[.!?]/.test(part) || part.indexOf('\n') !== -1 || part.indexOf('\r') !== -1)) {
                            if (curSent < maxSourceSent) curSent++;
                        }
                        html += escapeHtml(part);
                    }
                }
                tc.innerHTML = html;
            }
        } else if (divs.length === 1 && hasMultiSent) {
            var div = divs[0];
            var firstChild = (div.firstChild);
            if (firstChild && firstChild.nodeType === 1 && firstChild.tagName === 'SPAN' && firstChild.classList && firstChild.classList.contains('word')) {
                var childSpans = div.getElementsByTagName('span');
                for (var j = 0; j < childSpans.length; j++) {
                    var span = childSpans[j];
                    if (span.classList && span.classList.contains('word')) {
                        if (!span.classList.contains('hl-mvp')) span.classList.add('hl-mvp');
                        if (!span.getAttribute('data-line-idx')) span.setAttribute('data-line-idx', '0');
                        if (!span.getAttribute('data-sentence-idx')) span.setAttribute('data-sentence-idx', '1');
                        if (!span.getAttribute('data-word')) span.setAttribute('data-word', String((span.textContent || '').trim()));
                        if (!span.getAttribute('data-order')) span.setAttribute('data-order', String(j));
                        if (!span.getAttribute('data-testid')) span.setAttribute('data-testid', 'kw-translation-token');
                    }
                }
            } else {
                var rawText = div.textContent || div.innerText || '';
                var parts = tokenizeText(rawText);
                var html = '';
                var curSent = 1;
                var wordCounter = 0;
                for (var k = 0; k < parts.length; k++) {
                    var part = parts[k];
                    if (!part) continue;
                    if (k % 2 === 1) {
                        var lc = part.toLowerCase();
                        html += '<span class="word hl-mvp" data-word="' + escapeHtml(part) + '" data-order="' + wordCounter + '" data-lower-clean="' + escapeHtml(lc) + '" data-line-idx="0" data-sentence-idx="' + curSent + '" data-testid="kw-translation-token">' + escapeHtml(part) + '</span>';
                        wordCounter++;
                    } else {
                        if (hasMultiSent && (/[.!?]/.test(part) || part.indexOf('\n') !== -1 || part.indexOf('\r') !== -1)) {
                            if (curSent < maxSourceSent) curSent++;
                        }
                        html += escapeHtml(part);
                    }
                }
                div.innerHTML = html;
            }
        } else {
            var globalWordCounter = 0;
            for (var i = 0; i < divs.length; i++) {
                var div = divs[i];
                var divSentIdx = div.getAttribute('data-sentence-idx') || String(i + 1);
                div.setAttribute('data-sentence-idx', String(divSentIdx));
                div.setAttribute('data-line-idx', String(i));
                var firstChild = (div.firstChild);
                if (firstChild && firstChild.nodeType === 1 && firstChild.tagName === 'SPAN' && firstChild.classList && firstChild.classList.contains('word')) {
                    var childSpans = div.getElementsByTagName('span');
                    for (var j = 0; j < childSpans.length; j++) {
                        var span = childSpans[j];
                        if (span.classList && span.classList.contains('word')) {
                            if (!span.classList.contains('hl-mvp')) span.classList.add('hl-mvp');
                            if (!span.getAttribute('data-line-idx')) span.setAttribute('data-line-idx', String(i));
                            if (!span.getAttribute('data-sentence-idx')) span.setAttribute('data-sentence-idx', String(divSentIdx));
                            if (!span.getAttribute('data-word')) span.setAttribute('data-word', String((span.textContent || '').trim()));
                            if (!span.getAttribute('data-order')) span.setAttribute('data-order', String(globalWordCounter++));
                            if (!span.getAttribute('data-testid')) span.setAttribute('data-testid', 'kw-translation-token');
                        }
                    }
                } else {
                    var rawText = div.textContent || div.innerText || '';
                    var parts = tokenizeText(rawText);
                    var html = '';
                    for (var k = 0; k < parts.length; k++) {
                        var part = parts[k];
                        if (!part) continue;
                        if (k % 2 === 1) {
                            var lc = part.toLowerCase();
                            html += '<span class="word hl-mvp" data-word="' + escapeHtml(part) + '" data-order="' + globalWordCounter + '" data-lower-clean="' + escapeHtml(lc) + '" data-line-idx="' + i + '" data-sentence-idx="' + escapeHtml(divSentIdx) + '" data-testid="kw-translation-token">' + escapeHtml(part) + '</span>';
                            globalWordCounter++;
                        } else {
                            html += escapeHtml(part);
                        }
                    }
                    div.innerHTML = html;
                }
            }
        }

        applyTextProvenance(tc);

        buildLcIndex();
        if (typeof window.wireMvpEvents === 'function') {
            window.wireMvpEvents();
        }
        if (typeof window.updateBidirectionalHighlights === 'function') {
            window.updateBidirectionalHighlights();
        }
    }
    window.tokenizeTranslation = tokenizeTranslation;

    function buildLcIndex() {
        sourceSpansArray = [];
        transSpansArray = [];
        var sc = document.getElementById('source-container');
        if (sc) {
            var srcSpans = (sc.querySelectorAll('span.word'));
            if (srcSpans.length > 0) isMvpIndexBuilt = true;
            for (var i = 0; i < srcSpans.length; i++) {
                var span = srcSpans[i];
                var chunk = (span.closest ? span.closest('.kw-sentence-chunk') : span.parentElement);
                if (chunk && chunk.classList && chunk.classList.contains('kw-sentence-chunk') && chunk.style && chunk.style.display === 'none') {
                    continue;
                }
                span.setAttribute('data-mvp-idx', String(sourceSpansArray.length));
                span.setAttribute('data-mvp-type', 'source');
                if (!span.getAttribute('data-testid')) span.setAttribute('data-testid', 'kw-source-token');
                var sentIdx = span.getAttribute('data-sentence-idx');
                if (!sentIdx && chunk && chunk.getAttribute) {
                    sentIdx = chunk.getAttribute('data-sentence-idx');
                    if (sentIdx) span.setAttribute('data-sentence-idx', String(sentIdx));
                }
                sourceSpansArray.push(span);
            }
        }
        var tc = document.getElementById('translation-container');
        if (tc) {
            var tcSentIdx = tc.getAttribute('data-sentence-idx');
            var transSpans = (tc.querySelectorAll('span.word, span.hl-mvp'));
            for (var j = 0; j < transSpans.length; j++) {
                var span = transSpans[j];
                var chunk = (span.closest ? span.closest('div') : span.parentElement);
                if (chunk && chunk.style && chunk.style.display === 'none') {
                    continue;
                }
                span.setAttribute('data-mvp-idx', String(transSpansArray.length));
                span.setAttribute('data-mvp-type', 'trans');
                if (!span.getAttribute('data-testid')) span.setAttribute('data-testid', 'kw-translation-token');
                var spanSentIdx = span.getAttribute('data-sentence-idx');
                if (!spanSentIdx) {
                    if (chunk && chunk.getAttribute && chunk.getAttribute('data-sentence-idx')) {
                        spanSentIdx = chunk.getAttribute('data-sentence-idx');
                    } else if (tcSentIdx) {
                        spanSentIdx = tcSentIdx;
                    }
                    if (spanSentIdx) {
                        span.setAttribute('data-sentence-idx', String(spanSentIdx));
                    }
                }
                transSpansArray.push(span);
            }
        }
        window.sourceSpansArray = sourceSpansArray;
        window.transSpansArray = transSpansArray;
    }
    window.buildLcIndex = buildLcIndex;

    function wireActionToolbar() {
        var btnSame = (document.getElementById('kw-btn-same-lemma'));
        if (btnSame && !btnSame.__kw_bound) {
            btnSame.__kw_bound = true;
            btnSame.addEventListener('click', function (e) {
                e.preventDefault();
                if (typeof window.toggleHighlightSameLemma === 'function') {
                    window.toggleHighlightSameLemma();
                }
            });
            if (window.AppState && window.AppState.highlightSameLemma) {
                btnSame.classList.add('active');
            }
        }

        var btnFilter = (document.getElementById('kw-btn-filter-selected'));
        if (btnFilter && !btnFilter.__kw_bound) {
            btnFilter.__kw_bound = true;
            btnFilter.addEventListener('click', function (e) {
                e.preventDefault();
                if (typeof window.toggleFilterSelectedOnly === 'function') {
                    window.toggleFilterSelectedOnly();
                }
            });
            if (window.AppState && window.AppState.filterSelectedOnly) {
                btnFilter.classList.add('btn-filter-active');
                var table = document.getElementById('lemma-table');
                if (table) table.classList.add('kw-filter-selected-only');
            }
        }

        var btnSave = (document.getElementById('kw-btn-save'));
        if (btnSave && !btnSave.__kw_bound) {
            btnSave.__kw_bound = true;
            btnSave.addEventListener('click', function (e) {
                e.preventDefault();
                window.onSaveClick();
            });
        }

        var btnUpdate = (document.getElementById('kw-btn-update'));
        if (btnUpdate && !btnUpdate.__kw_bound) {
            btnUpdate.__kw_bound = true;
            btnUpdate.addEventListener('click', function (e) {
                e.preventDefault();
                window.onUpdateClick();
            });
        }

        var btnRetext = (document.getElementById('kw-btn-retext'));
        if (btnRetext && !btnRetext.__kw_bound) {
            btnRetext.__kw_bound = true;
            btnRetext.addEventListener('click', function (e) {
                e.preventDefault();
                window.onRetextClick();
            });
        }

        var btnReword = (document.getElementById('kw-btn-reword'));
        if (btnReword && !btnReword.__kw_bound) {
            btnReword.__kw_bound = true;
            btnReword.addEventListener('click', function (e) {
                e.preventDefault();
                window.onRewordClick();
            });
        }

        var btnExport = (document.getElementById('kw-btn-export'));
        if (btnExport && !btnExport.__kw_bound) {
            btnExport.__kw_bound = true;
            btnExport.addEventListener('click', function (e) {
                e.preventDefault();
                window.onSendToAnkiClick();
            });
        }

        var btnHand = (document.getElementById('kw-btn-hand-tool'));
        if (btnHand && !btnHand.__kw_bound) {
            btnHand.__kw_bound = true;
            btnHand.addEventListener('click', function (e) {
                e.preventDefault();
                window.onHandToolClick();
            });
        }

        var btnDelete = (document.getElementById('kw-btn-delete'));
        if (btnDelete && !btnDelete.__kw_bound) {
            btnDelete.__kw_bound = true;
            btnDelete.addEventListener('click', function (e) {
                e.preventDefault();
                window.onDeleteClick();
            });
        }

        var btnLangYes = (document.getElementById('kw-btn-lang-yes'));
        if (btnLangYes && !btnLangYes.__kw_bound) {
            btnLangYes.__kw_bound = true;
            btnLangYes.addEventListener('click', function (e) {
                e.preventDefault();
                window.onLangYes();
            });
        }

        var btnLangNo = (document.getElementById('kw-btn-lang-no'));
        if (btnLangNo && !btnLangNo.__kw_bound) {
            btnLangNo.__kw_bound = true;
            btnLangNo.addEventListener('click', function (e) {
                e.preventDefault();
                window.onLangNo();
            });
        }

        var btnLangCancel = (document.getElementById('kw-btn-lang-cancel'));
        if (btnLangCancel && !btnLangCancel.__kw_bound) {
            btnLangCancel.__kw_bound = true;
            btnLangCancel.addEventListener('click', function (e) {
                e.preventDefault();
                window.onLangCancel();
            });
        }
    }
    window.wireActionToolbar = wireActionToolbar;

    function getConfiguredLemmaColName() {
        var cfg = window.__CONFIG__ || {};
        return (typeof cfg.lemma_col_name === 'string' && cfg.lemma_col_name.trim())
            ? cfg.lemma_col_name.trim()
            : 'WordSource';
    }

    function getConfiguredInflectedColName() {
        var cfg = window.__CONFIG__ || {};
        return (typeof cfg.inflected_col_name === 'string' && cfg.inflected_col_name.trim())
            ? cfg.inflected_col_name.trim()
            : 'WordSourceInflectedForm';
    }

    function getConfiguredTransColName() {
        var cfg = window.__CONFIG__ || {};
        return (typeof cfg.trans_col_name === 'string' && cfg.trans_col_name.trim())
            ? cfg.trans_col_name.trim()
            : 'WordDestination';
    }

    function findSemanticCell(tr, className, configuredName, aliases) {
        if (!tr) return null;
        var tds = tr.getElementsByTagName('td');
        var expected = [];
        if (configuredName && String(configuredName).trim()) {
            expected.push(String(configuredName).trim().toLowerCase());
        }
        for (var a = 0; a < aliases.length; a++) {
            var norm = String(aliases[a]).trim().toLowerCase();
            if (norm && expected.indexOf(norm) === -1) expected.push(norm);
        }
        for (var i = 0; i < tds.length; i++) {
            var td = tds[i];
            if (td.classList && td.classList.contains('kw-tag-control')) continue;
            var col = td.getAttribute('data-col');
            if (col && expected.indexOf(String(col).trim().toLowerCase()) !== -1) return td;
        }
        if (className) {
            for (var j = 0; j < tds.length; j++) {
                var td2 = tds[j];
                if (td2.classList && td2.classList.contains('kw-tag-control')) continue;
                if (td2.classList && td2.classList.contains(className)) return td2;
            }
        }
        return null;
    }
    window.findSemanticCell = findSemanticCell;

    /** @param {string} text @returns {string} */
    function sanitizeSpokenText(text) {
        if (!text) return "";
        var s = String(text);
        if (s.indexOf('|||') !== -1) {
            var parts = s.split('|||');
            var cleanParts = [];
            for (var i = 0; i < parts.length; i++) {
                var p = sanitizeSpokenText(parts[i]);
                if (p) cleanParts.push(p);
            }
            return cleanParts.join(' ||| ');
        }
        // Strip 14-digit ZIDs
        s = s.replace(/(^|[^0-9])[0-9]{14}(?![0-9])/g, '$1 ');
        // Replace path separators, colons, and underscore delimiters with spaces
        s = s.replace(/[\/\\_:]/g, ' ');
        // Strip standalone numeric tokens
        s = s.replace(/(^|\s)[0-9]+(?=\s|$)/g, ' ');
        return s.replace(/\s+/g, ' ').trim();
    }
    window.sanitizeSpokenText = sanitizeSpokenText;

    function validOrderMap(val) {
        return (val && typeof val === 'object' && !Array.isArray(val)) ? val : null;
    }

    function pickFirstValidOrderMap(candidates) {
        for (var i = 0; i < candidates.length; i++) {
            var valid = validOrderMap(candidates[i]);
            if (valid) return valid;
        }
        return {};
    }

    function readBootPosOrderCandidates(boot) {
        if (!boot) return [];
        var bootUi = boot.ui_config ? boot.ui_config.pos_display_order : null;
        var bootSess = boot.session_data ? boot.session_data.pos_display_order : null;
        return [bootUi, boot.pos_display_order, bootSess];
    }

    function getConfiguredPosDisplayOrder() {
        var cfg = window.__CONFIG__ || {};
        var boot = window.AppState ? window.AppState.bootstrap : null;
        return pickFirstValidOrderMap([cfg.pos_display_order].concat(readBootPosOrderCandidates(boot)));
    }

    /** @param {string[]} headers @param {string} configuredName @param {string[]} aliases @param {boolean} required @param {string} label */
    function resolveHydrationColumnIndex(headers, configuredName, aliases, required, label) {
        var candidates = [];
        if (configuredName && String(configuredName).trim()) {
            candidates.push(String(configuredName).trim().toLowerCase());
        }
        aliases.forEach(function (alias) {
            var norm = String(alias).trim().toLowerCase();
            if (norm && candidates.indexOf(norm) === -1) candidates.push(norm);
        });
        var matches = [];
        for (var i = 0; i < headers.length; i++) {
            var hNorm = String(headers[i] == null ? '' : headers[i]).trim().toLowerCase();
            if (candidates.indexOf(hNorm) !== -1) {
                matches.push(i);
            }
        }
        if (matches.length > 1) {
            throw new Error('Ambiguous ' + label + ' column in hydration manifest');
        }
        if (matches.length === 0) {
            if (required) {
                throw new Error('Missing required ' + label + ' column in hydration manifest');
            }
            return -1;
        }
        return matches[0];
    }

    /** @param {unknown} raw @param {string} label @param {number} rowIdx @param {number} minVal */
    function parseHydrationIntCell(raw, label, rowIdx, minVal) {
        var text = String(raw == null ? '' : raw).trim();
        if (!/^[0-9]+$/.test(text) || Number(text) < minVal) {
            throw new Error('Invalid ' + label + ' at row ' + rowIdx);
        }
        return text;
    }

    /** @param {unknown} targets @param {number} rowIdx */
    function validateHydrationOccurrenceTargets(targets, rowIdx) {
        if (!Array.isArray(targets) || targets.length === 0) {
            throw new Error('Missing occurrence targets for grouped row ' + rowIdx);
        }
        return targets.map(function (t) {
            if (!t || typeof t !== 'object') {
                throw new Error('Malformed occurrence target at row ' + rowIdx);
            }
            var sVal = parseHydrationIntCell(t.sentence_idx, 'occurrence sentence_idx', rowIdx, 1);
            var tVal = parseHydrationIntCell(t.token_order, 'occurrence token_order', rowIdx, 0);
            return { sentence_idx: Number(sVal), token_order: Number(tVal) };
        });
    }

    /** @param {Record<string, any>} session @param {Record<string, any>|null} bootstrapPayload */
    function buildHydratedRowSpecs(session, bootstrapPayload) {
        var headers = session.headers;
        var dataRows = session.data_rows;
        if (!Array.isArray(headers) || !Array.isArray(dataRows)) {
            throw new Error('Invalid hydration payload: headers and data_rows must be arrays');
        }
        var roleFields = (session.role_fields && typeof session.role_fields === 'object')
            ? session.role_fields
            : ((bootstrapPayload && bootstrapPayload.role_fields && typeof bootstrapPayload.role_fields === 'object')
                ? bootstrapPayload.role_fields
                : {});

        var colSentIdx = resolveHydrationColumnIndex(
            headers, roleFields.sentence_index,
            ['SentenceSourceIndex', 'SentenceIndex', 'sentence_index', 'sentence_idx'], true, 'sentence_index'
        );
        var colTokenOrder = resolveHydrationColumnIndex(
            headers, roleFields.token_order,
            ['TokenOrder', 'token_order'], true, 'token_order'
        );
        var colInf = resolveHydrationColumnIndex(headers, roleFields.inflected, ['WordSourceInflectedForm', 'inflected'], false, 'inflected');
        var colLemma = resolveHydrationColumnIndex(headers, roleFields.lemma, ['WordSource', 'lemma'], false, 'lemma');
        var colDest = resolveHydrationColumnIndex(headers, roleFields.word_translation, ['WordDestination', 'word_translation'], false, 'word_translation');
        var colIpa = resolveHydrationColumnIndex(headers, roleFields.ipa, ['WordSourceIPA', 'ipa'], false, 'ipa');
        var colMorph = resolveHydrationColumnIndex(headers, roleFields.morphology, ['WordSourceMorphologyAI', 'morphology'], false, 'morphology');
        var colPos = resolveHydrationColumnIndex(headers, roleFields.pos, ['WordSourcePOS', 'pos'], false, 'pos');
        var colGen = resolveHydrationColumnIndex(headers, roleFields.gender, ['WordSourceGender', 'gender', 'g'], false, 'gender');
        var colSel = resolveHydrationColumnIndex(headers, roleFields.selected, ['DeskSelected', 'selected'], false, 'selected');
        var colAllIds = resolveHydrationColumnIndex(headers, roleFields.all_row_ids, ['all_row_ids', 'data-all-row-ids', 'all_ids'], false, 'all_row_ids');
        var colOcc = resolveHydrationColumnIndex(headers, roleFields.occurrence_data, ['occurrence_data', 'occ', 'data-occ'], false, 'occurrence_data');

        var explicitTargets = session.row_occurrence_targets !== undefined
            ? session.row_occurrence_targets
            : (bootstrapPayload && bootstrapPayload.row_occurrence_targets !== undefined ? bootstrapPayload.row_occurrence_targets : null);
        if (explicitTargets !== null && (!Array.isArray(explicitTargets) || explicitTargets.length !== dataRows.length)) {
            throw new Error('Incompatible row_occurrence_targets manifest length');
        }

        var atomicByIndex = Object.create(null);
        var rawSpecs = dataRows.map(function (row, idx) {
            if (!Array.isArray(row)) {
                throw new Error('Hydration row ' + idx + ' must be a positional array');
            }
            var sentIdxVal = parseHydrationIntCell(row[colSentIdx], 'sentence_index', idx, 1);
            var tokOrderVal = parseHydrationIntCell(row[colTokenOrder], 'token_order', idx, 0);
            atomicByIndex[String(idx)] = { sentence_idx: Number(sentIdxVal), token_order: Number(tokOrderVal) };
            var allIdsVal = (colAllIds !== -1 && row[colAllIds] != null) ? String(row[colAllIds]).trim() : '';
            var occVal = (colOcc !== -1 && row[colOcc] != null) ? String(row[colOcc]).trim() : '';
            var rawSel = (colSel !== -1 && row[colSel] != null) ? String(row[colSel]).trim().toLowerCase() : '';
            var isInitSel = (rawSel === '1' || rawSel === 'true') ||
                Boolean(window.AppState && Array.isArray(window.AppState.selected_ids) && window.AppState.selected_ids.indexOf(idx) !== -1);
            return {
                idx: idx,
                row: row,
                sentIdxVal: sentIdxVal,
                tokOrderVal: tokOrderVal,
                allIdsVal: allIdsVal,
                occVal: occVal,
                isInitSel: isInitSel
            };
        });

        return {
            cols: {
                inf: colInf, lemma: colLemma, dest: colDest, ipa: colIpa, morph: colMorph, pos: colPos, gen: colGen,
                infName: colInf !== -1 ? String(headers[colInf]) : 'WordSourceInflectedForm',
                lemmaName: colLemma !== -1 ? String(headers[colLemma]) : 'WordSource',
                destName: colDest !== -1 ? String(headers[colDest]) : 'WordDestination',
                ipaName: colIpa !== -1 ? String(headers[colIpa]) : 'WordSourceIPA',
                morphName: colMorph !== -1 ? String(headers[colMorph]) : 'WordSourceMorphologyAI',
                posName: colPos !== -1 ? String(headers[colPos]) : 'WordSourcePOS',
                genName: colGen !== -1 ? String(headers[colGen]) : 'WordSourceGender'
            },
            rows: rawSpecs.map(function (spec) {
                var targets;
                if (explicitTargets !== null) {
                    targets = validateHydrationOccurrenceTargets(explicitTargets[spec.idx], spec.idx);
                } else if (spec.allIdsVal) {
                    var groupParts = spec.allIdsVal.split(',').map(function (p) { return p.trim(); }).filter(Boolean);
                    if (groupParts.length > 1) {
                        targets = groupParts.map(function (gid) {
                            if (!Object.prototype.hasOwnProperty.call(atomicByIndex, gid)) {
                                throw new Error('Incompatible grouped row binding "' + gid + '" at row ' + spec.idx);
                            }
                            return atomicByIndex[gid];
                        });
                    } else {
                        targets = [atomicByIndex[String(spec.idx)]];
                    }
                } else {
                    targets = [atomicByIndex[String(spec.idx)]];
                }
                spec.occurrenceTargets = targets;
                return spec;
            })
        };
    }

    function hydrateSession(skipTabsInit) {
        var bootstrapEl = document.getElementById('kardenwort-bootstrap');
        var dataEl = document.getElementById('session-data');

        var rawBootstrap = bootstrapEl ? (bootstrapEl.textContent || '').trim() : '';
        var rawSession = dataEl ? (dataEl.textContent || '').trim() : '';

        var bootstrapPayload = null;
        if (rawBootstrap && rawBootstrap !== '{}') {
            try {
                bootstrapPayload = JSON.parse(rawBootstrap);
            } catch (err) {
                console.error('Error parsing #kardenwort-bootstrap JSON:', err);
                throw new Error('Malformed #kardenwort-bootstrap JSON: ' + (err instanceof Error ? err.message : String(err)));
            }
        }

        var sessionPayload = null;
        if (rawSession && rawSession !== '{}') {
            try {
                sessionPayload = JSON.parse(rawSession);
            } catch (err) {
                console.error('Error parsing #session-data JSON:', err);
                throw new Error('Malformed #session-data JSON: ' + (err instanceof Error ? err.message : String(err)));
            }
        }

        if (!bootstrapPayload && !sessionPayload) {
            return false;
        }

        var currentSignature = rawBootstrap + '\0' + rawSession;
        if (lastHydratedSignature === currentSignature) {
            return false;
        }
        lastHydratedSignature = currentSignature;

        var session = (bootstrapPayload && (bootstrapPayload.session_data || bootstrapPayload)) || sessionPayload || {};

        try {
            // Unpack Unified Bootstrap State into window globals & AppState
            if (bootstrapPayload) {
                window.__BOOTSTRAP__ = bootstrapPayload;
                window.__CONFIG__ = bootstrapPayload.ui_config || window.__CONFIG__ || {};
                window.AppState = window.AppState || {rows: {}, selectedOccurrences: {}, overviewSelections: {}, activeTokenSelections: []};
                window.AppState.config = window.__CONFIG__;
                window.AppState.bootstrap = bootstrapPayload;
                if (bootstrapPayload.sentence_cards) {
                    window.AppState.sentenceCards = bootstrapPayload.sentence_cards;
                    window.AppState.sentence_cards = bootstrapPayload.sentence_cards;
                    window.sentence_cards = bootstrapPayload.sentence_cards;
                }
                if (bootstrapPayload.delivery_mode) {
                    window.AppState.deliveryMode = bootstrapPayload.delivery_mode;
                }
            } else if (session) {
                window.__CONFIG__ = window.__CONFIG__ || {};
                window.AppState = window.AppState || {rows: {}, selectedOccurrences: {}, overviewSelections: {}, activeTokenSelections: []};
                window.AppState.config = window.__CONFIG__;
            }

            if (window.AppStore && typeof window.AppStore.dispatch === 'function') {
                window.AppStore.dispatch({ type: 'INIT_SESSION', payload: bootstrapPayload || session });
                window.__CONFIG__ = window.AppStore.getState().config;
            }
            window.POS_DISPLAY_ORDER_MAP = getConfiguredPosDisplayOrder();

            SESSION_ZID = session.session_zid || session.zid || (bootstrapPayload && (bootstrapPayload.session_zid || bootstrapPayload.zid)) || '';
            API_TOKEN = session.api_token || (bootstrapPayload && bootstrapPayload.api_token) || '';
            LANGUAGE = session.language || (bootstrapPayload && (bootstrapPayload.language || bootstrapPayload.lang)) || '';
            TARGET_LANG = session.target_lang || session.target_language || (bootstrapPayload && (bootstrapPayload.target_language || bootstrapPayload.target_lang)) || '';
            FINGERPRINT = session.fingerprint || '';
            SERVER_ENABLED = Boolean(session.server_enabled);
            window.AppState.is_lookup = Boolean(session.is_lookup || (bootstrapPayload && bootstrapPayload.is_lookup));
            if (session.server_url && typeof session.server_url === 'string') {
                SERVER_URL = session.server_url.replace(/\/+$/, '');
            } else if (bootstrapPayload && bootstrapPayload.server_url && typeof bootstrapPayload.server_url === 'string') {
                SERVER_URL = bootstrapPayload.server_url.replace(/\/+$/, '');
            }

            if (session.sentence_translation || session.translated_text) {
                window.AppState.translatedText = session.sentence_translation || session.translated_text;
                window.AppState.translated_text = window.AppState.translatedText || undefined;
            }
            if (session.source_text) {
                window.AppState.sourceText = session.source_text;
                window.AppState.source_text = session.source_text;
            }

            var sessZidEl = document.getElementById('session-zid');
            if (sessZidEl && SESSION_ZID) {
                sessZidEl.textContent = SESSION_ZID;
            }
            var sLangEl = document.getElementById('session-lang');
            if (sLangEl && LANGUAGE && !sLangEl.textContent.trim()) {
                sLangEl.textContent = LANGUAGE;
            }
            var sTargetLangEl = document.getElementById('session-target-lang');
            if (sTargetLangEl && TARGET_LANG && !sTargetLangEl.textContent.trim()) {
                sTargetLangEl.textContent = TARGET_LANG;
            }

            // Hydrate Header
            var titleEl = document.getElementById('session-title');
            if (titleEl && SESSION_ZID) {
                titleEl.textContent = 'Kardenwort Desk - ' + SESSION_ZID;
            }
            var badgeEl = document.getElementById('lang-badge');
            if (badgeEl) {
                badgeEl.textContent = (LANGUAGE || '') + ' \u2192 ' + (TARGET_LANG || '');
            }

            // Check mismatch
            var mismEl = document.getElementById('mismatch-info');
            var isMismatch = false;
            if (mismEl && (mismEl.textContent || '').trim() && (mismEl.textContent || '').trim() !== '{}') {
                try {
                    var mParsed = JSON.parse(mismEl.textContent || '{}');
                    if (mParsed && mParsed.is_mismatch) isMismatch = true;
                } catch(e) { console.error("[Bootstrap] Malformed #mismatch-info JSON:", e); }
            }
            if (!isMismatch && bootstrapPayload && bootstrapPayload.mismatch_info && bootstrapPayload.mismatch_info.is_mismatch) isMismatch = true;
            if (!isMismatch && session && session.mismatch_info && session.mismatch_info.is_mismatch) isMismatch = true;

            // Hydrate Source
            var srcEl = document.getElementById('source-container');
            if (isMismatch) {
                if (srcEl) srcEl.textContent = '';
            } else if (srcEl && !srcEl.children.length && !(srcEl.textContent || '').trim() && session.source_text) {
                srcEl.textContent = session.source_text;
            }

            // Hydrate Translation
            var transEl = document.getElementById('translation-container');
            if (isMismatch) {
                if (transEl) transEl.textContent = '';
            } else if (transEl && !transEl.children.length && !(transEl.textContent || '').trim() && session.sentence_translation) {
                transEl.textContent = session.sentence_translation;
            }

            // Hydrate Table
            var tbody = (document.querySelector('#lemma-table tbody'));
            if (isMismatch) {
                if (tbody) tbody.innerHTML = '';
            } else if (tbody && !tbody.children.length && session.data_rows && session.data_rows.length) {
                var hydratedPlan = null;
                try {
                    hydratedPlan = buildHydratedRowSpecs(session, bootstrapPayload);
                } catch (manifestErr) {
                    var errMsg = (manifestErr && manifestErr.message) ? manifestErr.message : String(manifestErr);
                    console.error('[Kardenwort] Hydration manifest validation failed:', manifestErr);
                    setStatusMessage('Error: ' + errMsg, true);
                    if (typeof window.showToast === 'function') {
                        window.showToast('Error: ' + errMsg, 'error');
                    } else {
                        pendingHydrationError = errMsg;
                    }
                }
                if (hydratedPlan) {
                    var cols = hydratedPlan.cols;
                    var fragment = document.createDocumentFragment();

                    var cellTestIds = {
                        'col-inflected': 'kw-cell-inflected',
                        'col-lemma': 'kw-cell-lemma',
                        'col-translation': 'kw-cell-translation',
                        'col-ipa': 'kw-cell-ipa',
                        'col-morphology': 'kw-cell-morphology',
                        'col-pos': 'kw-cell-pos',
                        'col-gender': 'kw-cell-gender'
                    };

                    /** @param {string} cls @param {string} colName @param {string|Node} text @param {boolean} isEditable */
                    function makeCell(cls, colName, text, isEditable) {
                        var td = document.createElement('td');
                        td.className = (isEditable ? 'editable ' : '') + cls;
                        if (colName) td.setAttribute('data-col', String(colName));
                        if (cellTestIds[cls]) td.setAttribute('data-testid', cellTestIds[cls]);
                        var scrollDiv = document.createElement('div');
                        scrollDiv.className = 'scrollable-cell';
                        var nodeVal = text;
                        if (nodeVal && typeof nodeVal === 'object' && nodeVal.nodeType) {
                            scrollDiv.appendChild(nodeVal);
                        } else {
                            scrollDiv.textContent = String(text || '');
                        }
                        td.appendChild(scrollDiv);
                        return td;
                    }

                    hydratedPlan.rows.forEach(function (spec) {
                        var row = spec.row;
                        var idx = spec.idx;
                        var tr = document.createElement('tr');
                        tr.setAttribute('data-row-id', String(idx));
                        tr.setAttribute('data-token-order', spec.tokOrderVal);
                        tr.setAttribute('data-sentence-idx', spec.sentIdxVal);
                        tr.setAttribute('data-occurrence-targets', JSON.stringify(spec.occurrenceTargets));
                        if (spec.allIdsVal) tr.setAttribute('data-all-row-ids', spec.allIdsVal);
                        if (spec.occVal) tr.setAttribute('data-occ', spec.occVal);
                        tr.setAttribute('data-selected', spec.isInitSel ? '1' : '0');
                        tr.setAttribute('data-filter-hidden', spec.isInitSel ? '0' : '1');
                        tr.setAttribute('data-testid', 'kw-lemma-row');
                        if (spec.isInitSel) {
                            tr.classList.add('selected', 'kw-row-selected');
                        }

                        if (!isServerDisabled()) {
                            var tdTag = document.createElement('td');
                            tdTag.className = 'kw-tag-control';
                            var cb = document.createElement('input');
                            cb.type = 'checkbox';
                            cb.className = 'kw-tag-checkbox';
                            cb.setAttribute('data-testid', 'kw-tag-checkbox');
                            cb.setAttribute('data-row-id', String(idx));
                            cb.setAttribute('data-token-order', spec.tokOrderVal);
                            cb.setAttribute('data-sentence-idx', spec.sentIdxVal);
                            if (spec.allIdsVal) cb.setAttribute('data-all-row-ids', spec.allIdsVal);
                            if (spec.occVal) cb.setAttribute('data-occ', spec.occVal);
                            cb.checked = spec.isInitSel;
                            cb.onchange = function () { window.kwToggleTag(cb, idx); };
                            tdTag.appendChild(cb);
                            tr.appendChild(tdTag);
                        }

                        var valInf = (cols.inf !== -1 && row[cols.inf] != null) ? row[cols.inf] : '';
                        var valLem = (cols.lemma !== -1 && row[cols.lemma] != null) ? row[cols.lemma] : '';
                        var valDest = (cols.dest !== -1 && row[cols.dest] != null) ? row[cols.dest] : '';
                        var valIpa = (cols.ipa !== -1 && row[cols.ipa] != null) ? row[cols.ipa] : '';
                        var valMorph = (cols.morph !== -1 && row[cols.morph] != null) ? row[cols.morph] : '';
                        var valPos = (cols.pos !== -1 && row[cols.pos] != null) ? row[cols.pos] : '';
                        var valGen = (cols.gen !== -1 && row[cols.gen] != null) ? row[cols.gen] : '';

                        tr.appendChild(makeCell('col-inflected', cols.infName, valInf, true));
                        tr.appendChild(makeCell('col-lemma', cols.lemmaName, valLem, true));
                        tr.appendChild(makeCell('col-translation', cols.destName, valDest, true));
                        tr.appendChild(makeCell('col-ipa', cols.ipaName, valIpa, false));
                        tr.appendChild(makeCell('col-morphology', cols.morphName, valMorph, false));
                        tr.appendChild(makeCell('col-pos', cols.posName, valPos, false));
                        tr.appendChild(makeCell('col-gender', cols.genName, valGen, false));

                        fragment.appendChild(tr);
                    });
                    tbody.appendChild(fragment);
                }
            }

            // Synchronize thead tag header with actual checkboxes
            var theadTr = (document.querySelector('#lemma-table thead tr'));
            if (theadTr) {
                var existingTagTh = (theadTr.querySelector('.kw-tag-header'));
                var hasCheckboxes = !! (document.querySelector('#lemma-table tbody .kw-tag-control, #lemma-table tbody .kw-tag-checkbox'));
                var shouldHaveTagHeader = !isServerDisabled() && hasCheckboxes;
                if (!shouldHaveTagHeader && existingTagTh) {
                    if (existingTagTh.parentNode) existingTagTh.parentNode.removeChild(existingTagTh);
                } else if (shouldHaveTagHeader && !existingTagTh) {
                    var newTh = document.createElement('th');
                    newTh.className = 'kw-tag-header';
                    newTh.innerHTML = '&#9733;';
                    theadTr.insertBefore(newTh, theadTr.firstChild);
                }
            }

            // Reset watchdog resolution state before re-evaluating skeletons on dynamic re-hydration
            window._kwWatchdogResolved = false;
            if (session.is_finished !== undefined || (bootstrapPayload && bootstrapPayload.is_finished !== undefined)) {
                window.AppState.isFinished = Boolean(
                    session.is_finished !== undefined ? session.is_finished : bootstrapPayload.is_finished
                );
            }

            // Invoke WorkspaceTabs.init() if multi-sentence session data is present (R9)
            var cardList = (bootstrapPayload && bootstrapPayload.sentence_cards) || (sessionPayload && sessionPayload.sentence_cards) || (window.AppState && window.AppState.sentenceCards);
            var cardScript = document.getElementById('sentence-cards');
            var cardCount = (cardList && cardList.length) || (cardScript ? 2 : 0);
            var isMultiMode = (bootstrapPayload && (bootstrapPayload.text_mode === 'multi')) || (sessionPayload && (sessionPayload.text_mode === 'multi'));
            var hasMultiSentence = (cardCount > 1) || isMultiMode;

            if (typeof tokenizeSource === 'function') tokenizeSource();
            if (typeof tokenizeTranslation === 'function') tokenizeTranslation();
            if (typeof buildLcIndex === 'function') buildLcIndex();
            if (typeof wireMvpEvents === 'function') wireMvpEvents();
            if (typeof wireActionToolbar === 'function') wireActionToolbar();
            if (typeof window.rebindTokenSpans === 'function') window.rebindTokenSpans();
            if (typeof window.rebindTableRows === 'function') window.rebindTableRows();
            if (!skipTabsInit && hasMultiSentence && window.WorkspaceTabs && typeof window.WorkspaceTabs.init === 'function') {
                window.WorkspaceTabs.init(cardList && cardList.length > 0 ? cardList : undefined);
            }

            if (SERVER_ENABLED && SESSION_ZID) {
                if (typeof window.initWatchdog === 'function') {
                    window.initWatchdog();
                }
                initSSE(SESSION_ZID);
            }

            if (window.AppState && !window.AppState.applyDeltas) {
                window.AppState.applyDeltas = function (data) {
                    if (!data) return;
                    if (data.stage === 'finished') {
                        window.AppState.isFinished = true;
                    }
                    if (data.translatedText || data.translated_text) {
                        var tText = data.translatedText || data.translated_text;
                        window.AppState.translatedText = tText;
                        window.AppState.translated_text = tText;
                        var tc = document.getElementById('translation-container');
                        if (tc) {
                            tc.innerHTML = canonicalTranslationHtml(tText);
                            tokenizeTranslation();
                        }
                    }
                    if (data.sourceText || data.source_text) {
                        var sText = data.sourceText || data.source_text;
                        window.AppState.sourceText = sText;
                        window.AppState.source_text = sText;
                        var sc = document.getElementById('source-container');
                        if (sc) {
                            sc.textContent = String(sText || '');
                            tokenizeSource();
                        }
                    }
                    if (data.textProvenance || data.text_provenance) {
                        window.AppState.textProvenance = data.textProvenance || data.text_provenance;
                    }
                    buildLcIndex();
                    if (typeof window.updateBidirectionalHighlights === 'function') {
                        window.updateBidirectionalHighlights();
                    }
                };
            }
            return true;
        } catch (e) {
            console.error('Error hydrating session data:', e);
            return false;
        }
    }
    window.hydrateSession = hydrateSession;

    /** Detect whether the page is hosted inside the native AHK GUI webview (launch_in_browser = false). */
    function isNativeAhkHost() {
        return window.location.protocol === 'file:' ||
               typeof window.ahkCall !== 'undefined' ||
               (window.external && typeof window.external.ahkCall !== 'undefined') ||
               !!(document.documentMode || window.ActiveXObject);
    }
    /** Apply the native AHK GUI host marker class when running inside the AHK webview host. */
    function checkAhkHost() {
        if (isNativeAhkHost()) {
            if (document.body && document.body.classList) {
                document.body.classList.add('kw-ahk-native-host');
            }
        }
    }
    checkAhkHost();

    /** @template {keyof HTMLElementEventMap} K @param {EventTarget} el @param {K} type @param {(this: HTMLElement, event: HTMLElementEventMap[K]) => void} fn */
    function addEvent(el, type, fn) {
        if (el.addEventListener) {
            el.addEventListener(type,  (fn), false);
        } else {
            var legacy = (el);
            if (legacy.attachEvent) legacy.attachEvent('on' + type,  (fn));
            else legacy[ ('on' + type)] = (fn);
        }
    }

    window.forceRepaint = function() {
        if (document.body) {
            return document.body.offsetHeight;
        }
        return 0;
    };

    window.__mvpInitialized = true;

    /** @param {Element|null|undefined} el @param {string} name */
    function removeClass(el, name) {
        if (el && el.classList && el.classList.contains(name)) {
            el.classList.remove(name);
        }
    }
    /** @param {Element|null|undefined} el @param {string} name */
    function addClass(el, name) {
        if (el && el.classList) {
            el.classList.add(name);
        }
    }
    /** @param {Element|null|undefined} el */
    function isPrimaryActiveWordSpan(el) {
        return !!(el && el.classList && (
            el.classList.contains('highlight-orange-active') ||
            el.classList.contains('highlight-purple-active') ||
            el.classList.contains('active-subtoken')
        ));
    }
    window.addClass = addClass;
    window.removeClass = removeClass;
    window.addEvent = addEvent;

    /** @param {Node|null} el */
    function isAttached(el) {
        while (el) {
            if (el === document.documentElement) return true;
            el = el.parentNode;
        }
        return false;
    }

    /** @param {string} providerName */
    function formatProviderSkeletonLabel(providerName) {
        if (!providerName) return "Loading...";
        var name = String(providerName).trim().toLowerCase();
        var map = {
            'argos': 'Argos...',
            'google': 'Google...',
            'deepl': 'DeepL...',
            'intellifiller': 'IntelliFiller...'
        };
        if (map[name]) return map[name];
        return name.charAt(0).toUpperCase() + name.slice(1) + '...';
    }
    window.formatProviderSkeletonLabel = formatProviderSkeletonLabel;

    /** @param {unknown} prov */
    function formatProvenanceTooltip(prov) {
        if (!prov) return "";
        var original = String(prov).trim();
        var p = original;
        if (p.indexOf('live:') === 0) {
            p = p.substring(5);
        } else if (p.indexOf('provider:') === 0) {
            p = p.substring(9);
        }
        var pLower = p.toLowerCase();
        if (pLower === 'argos') return 'Translated via Argos (offline)';
        if (pLower === 'google') return 'Translated via Google';
        if (pLower === 'deepl') return 'Translated via DeepL';
        if (pLower === 'lingva') return 'Translated via Lingva';
        if (pLower === 'intellifiller' || pLower === 'ai') return 'Translated via IntelliFiller (AI)';
        if (pLower === 'corpus:wordfill' || pLower === 'wordfill:corpus') {
            return 'Pre-filled from Corpus (WordFill)';
        }
        if (pLower.indexOf('corpus:wordfill:') === 0) {
            return 'Pre-filled from Corpus (ZID: ' + original.substring(16) + ')';
        }
        if (pLower === 'cached:sqlite') {
            return 'Loaded from session cache (SQLite)';
        }
        if (pLower === 'cached:file') {
            return 'Loaded from translation file cache';
        }
        if (pLower.indexOf('fallback:') === 0) {
            var pFb = original.substring(9);
            return 'Translated via fallback (' + pFb + ')';
        }
        if (original.indexOf('live:') === 0 || original.indexOf('provider:') === 0) {
            return 'Translated via ' + p.charAt(0).toUpperCase() + p.slice(1);
        }
        return original;
    }
    window.formatProvenanceTooltip = formatProvenanceTooltip;

    /** @param {unknown} translation @param {unknown=} provenance */
    function formatTranslationCellTooltip(translation, provenance) {
        var cleanTrans = String(translation || '').replace(/<[^>]+>/g, '').trim();
        if (!cleanTrans || cleanTrans.indexOf('skeleton-loader') !== -1) {
            return '';
        }
        var pTitle = formatProvenanceTooltip(provenance);
        if (pTitle) {
            return cleanTrans + ' (' + pTitle + ')';
        }
        return cleanTrans;
    }
    window.formatTranslationCellTooltip = formatTranslationCellTooltip;

    /** @param {string} text */
    function toUnicodeBold(text) {
        if (!text) return "";
        var res = "";
        for (var i = 0; i < text.length; i++) {
            var code = text.charCodeAt(i);
            if (code >= 65 && code <= 90) {
                res += String.fromCodePoint(0x1D5D4 + (code - 65));
            } else if (code >= 97 && code <= 122) {
                res += String.fromCodePoint(0x1D5EE + (code - 97));
            } else if (code >= 48 && code <= 57) {
                res += String.fromCodePoint(0x1D7EC + (code - 48));
            } else {
                res += text[i];
            }
        }
        return res;
    }

    /** @param {string} sentenceText @param {string} inflectedVal @param {number|string=} tokenOrder @param {string=} lemma */
    function formatInflectedTooltip(sentenceText, inflectedVal, tokenOrder, lemma) {
        if (!sentenceText) return (inflectedVal || "").trim();
        if (!inflectedVal) return sentenceText.trim();
        var targetIndices = {};
        if (tokenOrder !== undefined && tokenOrder !== null) {
            var tStr = String(tokenOrder).trim();
            if (tStr.indexOf('+') !== -1) {
                var parts = tStr.split('+');
                for (var i = 0; i < parts.length; i++) {
                    var num = parseInt(String(parts[i].trim()), 10);
                    if (!isNaN(num)) targetIndices[num] = true;
                }
            }
        }
        var targetWords = {};
        var lemmaClean = (lemma && String(lemma).trim()) ? String(lemma).trim().toLowerCase() : null;
        var rawComponents = String(inflectedVal || "").split(',');
        for (var c = 0; c < rawComponents.length; c++) {
            var comp = rawComponents[c].trim();
            if (!comp) continue;
            var compWords = (comp.toLowerCase().match(/[\p{L}\p{N}]+/gu) || comp.toLowerCase().match(/[a-zA-Z0-9äöüÄÖÜßа-яА-ЯёЁ]+/g) || []);
            var compFiltered = [];
            for (var j = 0; j < compWords.length; j++) {
                if (compWords[j] && !/^\d{14}$/.test(compWords[j])) {
                    compFiltered.push(compWords[j]);
                }
            }
            var isCompSlug = (comp.indexOf('+') === -1) && (comp.indexOf('-') !== -1 || comp.indexOf('_') !== -1 || /\b\d{14}\b/.test(comp));
            if (isCompSlug && lemmaClean) {
                var exactMatches = [];
                for (var m = 0; m < compFiltered.length; m++) {
                    if (compFiltered[m] === lemmaClean) exactMatches.push(compFiltered[m]);
                }
                if (exactMatches.length > 0) {
                    for (var e = 0; e < exactMatches.length; e++) targetWords[exactMatches[e]] = true;
                } else {
                    var stemMatches = [];
                    for (var s = 0; s < compFiltered.length; s++) {
                        var fw = compFiltered[s];
                        if (fw.length >= 3 && (fw.indexOf(lemmaClean) === 0 || lemmaClean.indexOf(fw) === 0)) {
                            stemMatches.push(fw);
                        }
                    }
                    if (stemMatches.length > 0) {
                        for (var sm = 0; sm < stemMatches.length; sm++) targetWords[stemMatches[sm]] = true;
                    } else {
                        for (var f = 0; f < compFiltered.length; f++) targetWords[compFiltered[f]] = true;
                    }
                }
            } else {
                for (var fwIdx = 0; fwIdx < compFiltered.length; fwIdx++) {
                    targetWords[compFiltered[fwIdx]] = true;
                }
            }
        }
        if (lemmaClean) {
            targetWords[lemmaClean] = true;
        }

        var tokens = [];
        try {
            tokens = sentenceText.split(/([\p{L}\p{N}]+)/u);
        } catch (e) {
            tokens = sentenceText.split(/([a-zA-Z0-9äöüÄÖÜßа-яА-ЯёЁ]+)/);
        }
        if (tokens.length === 1 && sentenceText.indexOf(' ') !== -1) {
            tokens = sentenceText.split(/([a-zA-Z0-9äöüÄÖÜßа-яА-ЯёЁ]+)/);
        }
        var wordIdx = 0;
        var hasIndices = Object.keys(targetIndices).length > 0;
        for (var k = 0; k < tokens.length; k++) {
            var tok = tokens[k];
            var isWord = false;
            try {
                isWord = /[\p{L}\p{N}]/u.test(tok);
            } catch (e) {
                isWord = /[a-zA-Z0-9äöüÄÖÜßа-яА-ЯёЁ]/.test(tok);
            }
            if (isWord) {
                var shouldBold = false;
                if (hasIndices && targetIndices.hasOwnProperty(wordIdx)) {
                    shouldBold = true;
                } else if (targetWords.hasOwnProperty(tok.toLowerCase())) {
                    shouldBold = true;
                }
                if (shouldBold) {
                    tokens[k] = toUnicodeBold(tok);
                }
                wordIdx++;
            }
        }
        var boldSentence = tokens.join('').trim();
        var boldHeader = toUnicodeBold(String(inflectedVal).trim());
        if (boldHeader && boldSentence) {
            return boldHeader + '\n' + boldSentence;
        }
        return boldSentence || boldHeader;
    }

    function readBootGrammarConfig(boot) {
        if (!boot) return null;
        return (boot.ui_config && boot.ui_config.grammar) || boot.grammar || null;
    }

    function getGrammarConfig() {
        if (typeof window === 'undefined') return null;
        if (window.__CONFIG__ && window.__CONFIG__.grammar) return window.__CONFIG__.grammar;
        return readBootGrammarConfig(window.AppState ? window.AppState.bootstrap : null);
    }

    /** @param {string} lemma @param {string=} gender @param {string=} lang @param {string=} pos */
    function formatLemmaTooltip(lemma, gender, lang, pos) {
        if (!lemma) return "";
        var cleanLemma = String(lemma).trim();
        if (!cleanLemma) return "";
        var currentLang = (lang || (typeof getSessionLang === 'function' ? getSessionLang() : '') || (window.AppConfig ? window.AppConfig.language : '')).toLowerCase();
        if (currentLang === 'de') {
            var lowerLemma = cleanLemma.toLowerCase();
            var grammar = getGrammarConfig();
            var articles = (grammar && Array.isArray(grammar.german_articles)) ? grammar.german_articles : [];
            for (var i = 0; i < articles.length; i++) {
                var art = articles[i];
                if (lowerLemma === art || lowerLemma.indexOf(art + " ") === 0) {
                    return cleanLemma;
                }
            }

            if (pos) {
                var posStr = String(pos).toLowerCase();
                var posParts = posStr.split(',').map(function(p) {
                    return p.trim().replace(/\.+$/, '');
                }).filter(Boolean);
                var nounTagsList = (grammar && Array.isArray(grammar.noun_tags)) ? grammar.noun_tags : [];
                var nonNounTagsList = (grammar && Array.isArray(grammar.non_noun_tags)) ? grammar.non_noun_tags : [];
                var hasNoun = false;
                var hasNonNoun = false;
                for (var j = 0; j < posParts.length; j++) {
                    if (nounTagsList.indexOf(posParts[j]) !== -1) hasNoun = true;
                    if (nonNounTagsList.indexOf(posParts[j]) !== -1) hasNonNoun = true;
                }
                if (hasNonNoun && !hasNoun) {
                    return cleanLemma;
                }
            } else {
                if (/^[a-zäöüß]/.test(cleanLemma)) {
                    return cleanLemma;
                }
                var pronouns = (grammar && Array.isArray(grammar.german_pronouns)) ? grammar.german_pronouns : [];
                if (pronouns.indexOf(lowerLemma) !== -1) {
                    return cleanLemma;
                }
            }

            var g = (gender ? String(gender).trim().replace(/\.+$/, '').toLowerCase() : "");
            if (g === 'm' || g === 'masc' || g === 'masculine' || g === 'der') return 'der ' + cleanLemma;
            if (g === 'f' || g === 'fem' || g === 'feminine' || g === 'die') return 'die ' + cleanLemma;
            if (g === 'n' || g === 'neut' || g === 'neuter' || g === 'das') return 'das ' + cleanLemma;
        }
        return cleanLemma;
    }

    /** @param {string} posVal @returns {string} */
    function formatPosTooltip(posVal) {
        if (!posVal) return "";
        var pClean = String(posVal).trim();
        if (!pClean) return "";
        if (pClean.indexOf(',') !== -1) {
            var parts = pClean.split(',').map(function(p) { return formatPosTooltip(p.trim()); }).filter(Boolean);
            return parts.join(', ');
        }
        var grammar = getGrammarConfig();
        if (grammar) {
            if (grammar.pos_full_name_map && grammar.pos_full_name_map[pClean]) return grammar.pos_full_name_map[pClean];
            var posMap = grammar.pos_full_name_map;
            if (posMap) {
                if (posMap[pClean.toUpperCase()]) return posMap[pClean.toUpperCase()];
                if (posMap[pClean.toLowerCase()]) return posMap[pClean.toLowerCase()];
                var pStripped = pClean.replace(/\.+$/, '').toLowerCase();
                if (posMap[pStripped]) return posMap[pStripped];
            }
        }
        return pClean;
    }

    /** @param {string|undefined} lemma @param {string} genderCode */
    function detectGermanGenderSuffix(lemma, genderCode) {
        if (!lemma) return null;
        var w = String(lemma).trim().toLowerCase();
        if (!w) return null;

        var grammar = getGrammarConfig();
        if (!grammar) return null;
        var mascSuffixes = Array.isArray(grammar.suffixes_masculine) ? grammar.suffixes_masculine : [];
        var femSuffixes = Array.isArray(grammar.suffixes_feminine) ? grammar.suffixes_feminine : [];
        var neutSuffixes = Array.isArray(grammar.suffixes_neuter) ? grammar.suffixes_neuter : [];
        var excludedEnt = Array.isArray(grammar.suffix_excluded_ent) ? grammar.suffix_excluded_ent : [];
        var excludedIn = Array.isArray(grammar.suffix_excluded_in) ? grammar.suffix_excluded_in : [];

        if (genderCode === 'm') {
            for (var i = 0; i < mascSuffixes.length; i++) {
                var suf = mascSuffixes[i];
                if (suf === 'ent' && excludedEnt.some(function(ex) { return w.endsWith(ex); })) continue;
                var minLen = (suf === 'mann' || suf === 'or') ? 4 : (suf === 'partner' ? 7 : (suf === 'ismus' ? 6 : 5));
                if (w.length >= minLen && w.endsWith(suf)) {
                    return '-' + suf;
                }
            }
        } else if (genderCode === 'f') {
            for (var j = 0; j < femSuffixes.length; j++) {
                var sufF = femSuffixes[j];
                if (sufF === 'in') {
                    if (w.length > 4 && excludedIn.indexOf(w) === -1 && w.endsWith('in')) {
                        return '-in';
                    }
                } else {
                    var minLenF = (sufF === 'ik' || sufF === 'ei') ? 4 : (sufF === 'schaft' ? 6 : 5);
                    if (w.length >= minLenF && w.endsWith(sufF)) {
                        return '-' + sufF;
                    }
                }
            }
        } else if (genderCode === 'n') {
            for (var k = 0; k < neutSuffixes.length; k++) {
                var sufN = neutSuffixes[k];
                var minLenN = (sufN === 'tum' || sufN === 'um') ? 4 : 5;
                if (w.length >= minLenN && w.endsWith(sufN)) {
                    return '-' + sufN;
                }
            }
        }
        return null;
    }

    /** @param {unknown} provenance */
    function isAiProvenance(provenance) {
        if (!provenance) return false;
        var pStr = String(provenance).trim().toLowerCase();
        return pStr.indexOf('intellifiller') !== -1 || pStr === 'ai' || pStr === 'live:ai';
    }

    /** @param {string} genderVal @param {string=} lemma @param {string=} provenance */
    function formatGenderTooltip(genderVal, lemma, provenance) {
        if (!genderVal) return "";
        var gClean = String(genderVal).trim().replace(/\.+$/, '').toLowerCase();
        var grammar = getGrammarConfig();
        var genderMap = (grammar && grammar.gender_full_name_map && typeof grammar.gender_full_name_map === 'object')
            ? grammar.gender_full_name_map
            : {};
        if (!genderMap[gClean]) return "";
        var genderName = genderMap[gClean];

        var gCode = "";
        if (gClean === 'm' || gClean === 'masc' || gClean === 'masculine' || gClean === 'der') gCode = 'm';
        else if (gClean === 'f' || gClean === 'fem' || gClean === 'feminine' || gClean === 'die') gCode = 'f';
        else if (gClean === 'n' || gClean === 'neut' || gClean === 'neuter' || gClean === 'das') gCode = 'n';

        var aiFlag = isAiProvenance(provenance);
        var suffix = detectGermanGenderSuffix(lemma, gCode);

        if (aiFlag && suffix) {
            return genderName + " (AI: IntelliFiller · Suffix: " + suffix + ")";
        } else if (suffix) {
            return genderName + " (Suffix: " + suffix + ")";
        } else if (aiFlag) {
            return genderName + " (AI: IntelliFiller)";
        }
        return genderName;
    }

    /** @param {string} classVal @param {string} role */
    function formatClassificationTooltip(classVal, role) {
        if (!classVal) return "";
        var valStr = String(classVal).trim();
        if (!valStr) return "";
        if (valStr.indexOf(':') !== -1) {
            var parts = valStr.split(':');
            var prefix = parts[0].trim();
            var level = parts.slice(1).join(':').trim();
            return (prefix.charAt(0).toUpperCase() + prefix.slice(1)) + ': ' + level;
        }
        if (role) {
            var r = String(role).trim();
            if (r.toLowerCase().indexOf('classification') === 0) {
                r = r.substring(14).trim();
            }
            if (r) {
                return (r.charAt(0).toUpperCase() + r.slice(1)) + ': ' + valStr;
            }
        }
        return valStr;
    }

    /** @param {string} genderVal */
    function formatGenderBadge(genderVal) {
        if (!genderVal) return "";
        var g = String(genderVal).trim();
        if (g.indexOf('<span') !== -1) {
            var m = g.match(/\bkw-gender-(m|f|n)\b/i);
            if (m) {
                var code = m[1].toLowerCase();
                return '<span class="kw-gender kw-gender-' + code + '">' + code + '</span>';
            }
            return "";
        }
        var gLower = g.replace(/\.+$/, '').toLowerCase();
        if (gLower === 'm' || gLower === 'masc' || gLower === 'masculine' || gLower === 'der') {
            return '<span class="kw-gender kw-gender-m">m</span>';
        } else if (gLower === 'f' || gLower === 'fem' || gLower === 'feminine' || gLower === 'die') {
            return '<span class="kw-gender kw-gender-f">f</span>';
        } else if (gLower === 'n' || gLower === 'neut' || gLower === 'neuter' || gLower === 'das') {
            return '<span class="kw-gender kw-gender-n">n</span>';
        }
        return "";
    }

    window.toUnicodeBold = toUnicodeBold;
    window.formatInflectedTooltip = formatInflectedTooltip;
    window.formatLemmaTooltip = formatLemmaTooltip;
    window.formatPosTooltip = formatPosTooltip;
    window.formatGenderTooltip = formatGenderTooltip;
    window.detectGermanGenderSuffix = detectGermanGenderSuffix;
    window.formatClassificationTooltip = formatClassificationTooltip;
    window.formatGenderBadge = formatGenderBadge;

    function getTextBaseProvider() {
        var el = document.getElementById('text-base-provider');
        if (el) {
            var val = (el.textContent || el.innerText || '').trim();
            if (val) return val;
        }
        if (window.AppState && (window.AppState.activeTextProvider || window.AppState.active_text_provider)) {
            return window.AppState.activeTextProvider || window.AppState.active_text_provider;
        }
        return 'google';
    }

    function getLemmaBaseProvider() {
        var el = document.getElementById('lemma-base-provider');
        if (el) {
            var val = (el.textContent || el.innerText || '').trim();
            if (val) return val;
        }
        if (window.AppState && (window.AppState.activeLemmaProvider || window.AppState.active_lemma_provider)) {
            return window.AppState.activeLemmaProvider || window.AppState.active_lemma_provider;
        }
        return 'google';
    }

    /** @param {string|null} taskType @param {string} newProvider */
    function updateActiveProvider(taskType, newProvider) {
        if (!newProvider) return;
        var provStr = String(newProvider).trim();
        if (provStr.indexOf('live:') === 0) {
            provStr = provStr.substring(5).trim();
        }
        if (!provStr || provStr.toLowerCase() === 'default') return;
        var pLower = provStr.toLowerCase();
        var label = formatProviderSkeletonLabel(pLower);
        var capProv = pLower.charAt(0).toUpperCase() + pLower.slice(1);
        if (pLower === 'deepl') capProv = 'DeepL';
        else if (pLower === 'intellifiller') capProv = 'IntelliFiller';

        var tType = taskType ? String(taskType).trim().toLowerCase() : null;
        var isText = (!tType || tType === 'text' || tType === 'sentence' || tType === 'all');
        var isLemma = (!tType || tType === 'lemma' || tType === 'word' || tType === 'all');

        if (!window.AppState) window.AppState = {rows: {}, selectedOccurrences: {}, overviewSelections: {}, activeTokenSelections: []};

        // 1. Synchronize base provider script tags and AppState
        if (isText) {
            var textEl = document.getElementById('text-base-provider');
            if (textEl) textEl.textContent = pLower;
            window.AppState.activeTextProvider = pLower;
            window.AppState.active_text_provider = pLower;
        }
        if (isLemma) {
            var lemmaEl = document.getElementById('lemma-base-provider');
            if (lemmaEl) lemmaEl.textContent = pLower;
            window.AppState.activeLemmaProvider = pLower;
            window.AppState.active_lemma_provider = pLower;
        }
        window.AppState.activeProvider = pLower;
        window.AppState.active_provider = pLower;

        // 2. Dynamically synchronize text translation skeletons
        var updateSkeletonHtml = /** @param {string|undefined} html */ function(html) {
            if (!html || html.indexOf('skeleton-loader') === -1) return html;
            return html.replace(/(<span[^>]*class="[^"]*skeleton-loader[^"]*"[^>]*>)([^]*?)(<[/]span>)/gi, function(match, openTag, innerText, closeTag) {
                var newOpenTag = openTag;
                if (newOpenTag.indexOf('title=') !== -1) {
                    newOpenTag = newOpenTag.replace(/title="[^"]*"/i, 'title="' + escapeHtml(label) + '"');
                } else {
                    newOpenTag = newOpenTag.replace(/<span/i, '<span title="' + escapeHtml(label) + '"');
                }
                if (newOpenTag.indexOf('data-tooltip=') !== -1) {
                    newOpenTag = newOpenTag.replace(/data-tooltip="[^"]*"/i, 'data-tooltip="' + escapeHtml(capProv) + '"');
                }
                return newOpenTag + escapeHtml(label) + closeTag;
            });
        };

        if (isText) {
            var tc = document.getElementById('translation-container');
            if (tc) {
                var isPendingTc = tc.classList.contains('skeleton-loader') ||
                                  tc.getAttribute('data-pending') === 'true' ||
                                   (tc.querySelector('.skeleton-loader')) !== null ||
                                   (tc.querySelector('[data-pending="true"]')) !== null;
                if (isPendingTc) {
                    var childSkels = (tc.querySelectorAll('.skeleton-loader, [data-pending="true"]'));
                    if (childSkels.length > 0) {
                        for (var i = 0; i < childSkels.length; i++) {
                            if (childSkels[i].textContent !== label) childSkels[i].textContent = label;
                            if (childSkels[i].getAttribute('title') !== String(label)) childSkels[i].setAttribute('title', String(label));
                            if (childSkels[i].getAttribute('data-tooltip') !== String(capProv)) childSkels[i].setAttribute('data-tooltip', String(capProv));
                        }
                    } else if (tc.classList.contains('skeleton-loader') || tc.getAttribute('data-pending') === 'true') {
                        if (tc.textContent !== label) tc.textContent = label;
                        if (tc.getAttribute('title') !== String(label)) tc.setAttribute('title', String(label));
                        if (tc.getAttribute('data-tooltip') !== String(capProv)) tc.setAttribute('data-tooltip', String(capProv));
                    }
                }
            }
            if (window.WorkspaceTabs && typeof window.WorkspaceTabs.getCards === 'function') {
                var cards = window.WorkspaceTabs.getCards();
                if (cards && cards.length > 0) {
                    for (var c = 0; c < cards.length; c++) {
                        if (cards[c].translated_text && String(cards[c].translated_text).indexOf('skeleton-loader') !== -1) {
                            var nextCardTrans = updateSkeletonHtml(cards[c].translated_text);
                            if (nextCardTrans !== cards[c].translated_text) {
                                cards[c].translated_text = nextCardTrans;
                            }
                        }
                    }
                }
            }
        }

        // 3. Dynamically synchronize lemma translation skeletons in table rows
        if (isLemma) {
            var tableSkels = (document.querySelectorAll('td.col-translation .skeleton-loader, td.col-translation[data-pending="true"] .skeleton-loader, td[data-col="WordDestination"] .skeleton-loader, td[data-col="word_translation"] .skeleton-loader'));
            for (var k = 0; k < tableSkels.length; k++) {
                var tSk = tableSkels[k];
                if (tSk.textContent !== label) tSk.textContent = label;
                if (tSk.getAttribute('title') !== String(label)) tSk.setAttribute('title', String(label));
                if (tSk.getAttribute('data-tooltip') !== String(capProv)) tSk.setAttribute('data-tooltip', String(capProv));
            }
            if (window.WorkspaceTabs && typeof window.WorkspaceTabs.getCards === 'function') {
                var wCards = window.WorkspaceTabs.getCards();
                if (wCards && wCards.length > 0) {
                    for (var wc = 0; wc < wCards.length; wc++) {
                        if (wCards[wc].words) {
                            for (var wi = 0; wi < (wCards[wc].words || []).length; wi++) {
                                var wordObj = (wCards[wc].words || [])[wi];
                                if (wordObj.is_pending) {
                                    if (wordObj.pending_provider !== pLower) {
                                        wordObj.pending_provider = pLower;
                                        wordObj.row_html = null;
                                    }
                                } else if (wordObj.translation && wordObj.translation.indexOf('skeleton-loader') !== -1) {
                                    var nextWordTrans = updateSkeletonHtml(wordObj.translation);
                                    if (nextWordTrans !== wordObj.translation) {
                                        wordObj.translation = nextWordTrans;
                                        wordObj.row_html = null;
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    window.getTextBaseProvider = getTextBaseProvider;
    window.getLemmaBaseProvider = getLemmaBaseProvider;
    window.updateActiveProvider = updateActiveProvider;

    var mvpBookmarks = [];
    var mvpN = 3;
    var mvpRainbowMode = true;
    var mvpHighlightEnabled = true;

    var scriptEl = (document.getElementById('hl-mvp-script'));
    if (scriptEl) {
        var dr = scriptEl.getAttribute('data-rainbow');
        if (dr !== null) mvpRainbowMode = (dr === '1' || dr === 'true');
        var db = scriptEl.getAttribute('data-bookmarks');
        if (db) mvpN = parseInt(String(db), 10);
        var de = scriptEl.getAttribute('data-enabled');
        if (de !== null) mvpHighlightEnabled = (de === '1' || de === 'true');
    }
    if (window.__mvpBookmarks) mvpN = parseInt(String(window.__mvpBookmarks), 10);
    if (isNaN(mvpN) || mvpN < 1) mvpN = 3;

    function normalizeMvpRainbowSlot(slot) {
        var n = parseInt(String(slot), 10);
        if (isNaN(n)) return 0;
        return ((n % 8) + 8) % 8;
    }

    function pickNextRainbowSlot(bookmarks, maxSlots) {
        var counts = [0, 0, 0, 0, 0, 0, 0, 0];
        for (var i = 0; i < bookmarks.length; i++) {
            if (bookmarks[i] && bookmarks[i].slot !== undefined && bookmarks[i].slot !== null) {
                counts[normalizeMvpRainbowSlot(bookmarks[i].slot)] += 1;
            }
        }
        var limit = Math.min(Math.max(Number(maxSlots) || 1, 1), 8);
        var bestSlot = 0;
        var bestCount = Infinity;
        for (var s = 0; s < limit; s++) {
            if (counts[s] < bestCount) {
                bestCount = counts[s];
                bestSlot = s;
                if (bestCount === 0) break;
            }
        }
        return bestSlot;
    }

    function stripMvpPinClasses(el) {
        if (!el) return;
        removeClass(el, 'hl-mvp-pin');
        for (var k = 0; k < 8; k++) {
            removeClass(el, 'hl-mvp-pin-' + k);
        }
        if (el.classList && el.classList.length > 0) {
            var extra = [];
            for (var c = 0; c < el.classList.length; c++) {
                if (/^hl-mvp-pin-\d+$/.test(el.classList[c])) extra.push(el.classList[c]);
            }
            for (var e = 0; e < extra.length; e++) removeClass(el, extra[e]);
        }
    }

    function refreshBookmarkClasses() {
        for (var i = 0; i < sourceSpansArray.length; i++) {
            stripMvpPinClasses(sourceSpansArray[i]);
        }
        for (var j = 0; j < transSpansArray.length; j++) {
            stripMvpPinClasses(transSpansArray[j]);
        }
        var tRows = (document.querySelectorAll('#lemma-table tbody tr[data-row-id], #lemma-table tr[data-row-id]'));
        for (var rIdx = 0; rIdx < tRows.length; rIdx++) {
            stripMvpPinClasses(tRows[rIdx]);
        }
        for (var m = 0; m < mvpBookmarks.length; m++) {
            var b = mvpBookmarks[m];
             var mappedRowIds = [];
            var slotClass = (mvpRainbowMode && b.slot !== undefined)
                ? ('hl-mvp-pin-' + normalizeMvpRainbowSlot(b.slot))
                : '';
            if (b.srcSpan) {
                addClass(b.srcSpan, 'hl-mvp-pin');
                if (slotClass) addClass(b.srcSpan, slotClass);
                var td = (typeof window.findTokenData === 'function') ? window.findTokenData(b.srcSpan) : null;
                if (!td && window.findTokenDataByVisualIdx) {
                    var wIdxAttr = b.srcSpan.getAttribute('data-word-idx');
                    if (wIdxAttr !== null) td = window.findTokenDataByVisualIdx(wIdxAttr);
                }
                if (td) {
                    if (td.atomic_row_ids && td.atomic_row_ids.length > 0) {
                        mappedRowIds = mappedRowIds.concat(td.atomic_row_ids);
                    } else if (td.row_ids && td.row_ids.length > 0) {
                        mappedRowIds = mappedRowIds.concat(td.row_ids);
                    } else if (td.atomic_id !== undefined && td.atomic_id !== null) {
                        mappedRowIds.push(td.atomic_id);
                    }
                }
            }
            if (b.transSpan) {
                addClass(b.transSpan, 'hl-mvp-pin');
                if (slotClass) addClass(b.transSpan, slotClass);
            }
            if (mappedRowIds.length > 0) {
                for (var rIdx = 0; rIdx < tRows.length; rIdx++) {
                    var rEl = tRows[rIdx];
                    var rIdStr = String(rEl.getAttribute('data-row-id'));
                    var rIdInt = parseInt(String(rIdStr), 10);
                    var matched = (mappedRowIds.indexOf(rIdInt) !== -1 || mappedRowIds.indexOf(rIdStr) !== -1);
                    if (!matched && window.getRowGroupIds) {
                        var pList = window.getRowGroupIds(rEl);
                        for (var p = 0; p < pList.length; p++) {
                            if (mappedRowIds.indexOf(parseInt(String(pList[p]), 10)) !== -1 || mappedRowIds.indexOf(pList[p]) !== -1) {
                                matched = true;
                                break;
                            }
                        }
                    }
                    if (matched) {
                        addClass(rEl, 'hl-mvp-pin');
                        if (slotClass) addClass(rEl, slotClass);
                    }
                }
            }
        }
    }
    window.refreshBookmarkClasses = refreshBookmarkClasses;

    /** @param {number} idx @param {boolean} isSource */
    function getTargetIdx(idx, isSource) {
        var sourceArray = isSource ? sourceSpansArray : transSpansArray;
        var targetArray = isSource ? transSpansArray : sourceSpansArray;
        if (!targetArray || targetArray.length === 0) return -1;
        var span = sourceArray[idx];
        if (!span) return -1;

        var spanSentIdx = span.getAttribute('data-sentence-idx');
        var spanLineIdx = span.getAttribute('data-line-idx') || "0";

        // Tier 1: Sentence Scope resolution
        var sourceSentPool = [];
        var targetSentPool = [];

        if (spanSentIdx) {
            for (var s = 0; s < sourceArray.length; s++) {
                if (sourceArray[s].getAttribute('data-sentence-idx') === spanSentIdx) {
                    sourceSentPool.push(s);
                }
            }
            for (var t = 0; t < targetArray.length; t++) {
                if (targetArray[t].getAttribute('data-sentence-idx') === spanSentIdx) {
                    targetSentPool.push(t);
                }
            }
        }

        // If no matching sentence target pool exists (or child tab context isolation):
        if (targetSentPool.length === 0) {
            sourceSentPool = [];
            for (var s2 = 0; s2 < sourceArray.length; s2++) {
                sourceSentPool.push(s2);
            }
            targetSentPool = [];
            for (var t2 = 0; t2 < targetArray.length; t2++) {
                targetSentPool.push(t2);
            }
        }

        // Tier 2: Line / Cue Scope resolution
        var distinctSourceLines = {};
        for (var i = 0; i < sourceSentPool.length; i++) {
            var l = sourceArray[sourceSentPool[i]].getAttribute('data-line-idx') || "0";
            distinctSourceLines[l] = true;
        }
        var distinctTargetLines = {};
        for (var j = 0; j < targetSentPool.length; j++) {
            var l2 = targetArray[targetSentPool[j]].getAttribute('data-line-idx') || "0";
            distinctTargetLines[l2] = true;
        }

        var sourcePool = sourceSentPool;
        var targetPool = targetSentPool;

        var sourceLineCount = Object.keys(distinctSourceLines).length;
        var targetLineCount = Object.keys(distinctTargetLines).length;

        if (sourceLineCount > 1 && targetLineCount > 1) {
            var subSourceLinePool = [];
            var subTargetLinePool = [];
            for (var si = 0; si < sourceSentPool.length; si++) {
                var sIdx = sourceSentPool[si];
                if ((sourceArray[sIdx].getAttribute('data-line-idx') || "0") === spanLineIdx) {
                    subSourceLinePool.push(sIdx);
                }
            }
            for (var ti = 0; ti < targetSentPool.length; ti++) {
                var tIdx = targetSentPool[ti];
                if ((targetArray[tIdx].getAttribute('data-line-idx') || "0") === spanLineIdx) {
                    subTargetLinePool.push(tIdx);
                }
            }
            if (subTargetLinePool.length > 0 && subSourceLinePool.length > 0) {
                sourcePool = subSourceLinePool;
                targetPool = subTargetLinePool;
            }
        }

        // Tier 3: Positional ratio & Defensive fallback
        if (targetPool.length === 0) {
            targetPool = [];
            for (var tf = 0; tf < targetArray.length; tf++) targetPool.push(tf);
            sourcePool = [];
            for (var sf = 0; sf < sourceArray.length; sf++) sourcePool.push(sf);
        }

        if (targetPool.length === 0) return -1;
        if (sourcePool.length <= 1 || targetPool.length <= 1) return targetPool[0];

        var sourcePos = 0;
        for (var k = 0; k < sourcePool.length; k++) {
            if (sourcePool[k] === idx) {
                sourcePos = k;
                break;
            }
        }

        var ratio = sourcePos / (sourcePool.length - 1);
        var targetPos = Math.round(ratio * (targetPool.length - 1));
        if (targetPos < 0) targetPos = 0;
        if (targetPos >= targetPool.length) targetPos = targetPool.length - 1;
        return targetPool[targetPos];
    }
    window.getTargetIdx = getTargetIdx;

    function resolveMvpSourceSpan(el) {
        if (!el) return null;
        if (el.getAttribute('data-mvp-type') === 'source') return el;
        var idxStr = el.getAttribute('data-mvp-idx');
        if (idxStr === null || idxStr === '') return null;
        var targetIdx = getTargetIdx(parseInt(String(idxStr), 10), false);
        return (targetIdx >= 0 && sourceSpansArray[targetIdx]) ? sourceSpansArray[targetIdx] : null;
    }

    function resolveCanonicalSpanTokens(span) {
        var out = { lemma: '', clean: '' };
        if (!span) return out;
        var td = (typeof window.findTokenData === 'function') ? window.findTokenData(span) : null;
        if (td && td.lemma) out.lemma = String(td.lemma).trim().toLowerCase();
        var cleanAttr = (td && td.lower_clean) || span.getAttribute('data-lower-clean') || '';
        if (cleanAttr) {
            out.clean = String(cleanAttr).trim().toLowerCase();
        } else if (!span.classList || !span.classList.contains('flipped')) {
            out.clean = (span.getAttribute('data-word') || span.textContent || '').trim().toLowerCase();
        }
        return out;
    }

    function resolveMvpTableRowId(srcSpan) {
        if (!srcSpan) return null;
        if (typeof window.findTokenData === 'function') {
            var td = window.findTokenData(srcSpan);
            if (td && td.atomic_row_ids && td.atomic_row_ids.length > 0) return td.atomic_row_ids[0];
            if (td && td.row_ids && td.row_ids.length > 0) return td.row_ids[0];
        }
        return srcSpan.getAttribute('data-row-id');
    }

    function isCoordSelectedInMap(map, baseKey) {
        if (!map || !baseKey) return false;
        if (map[baseKey]) return true;
        var prefix = baseKey + ':';
        var keys = Object.keys(map);
        for (var i = 0; i < keys.length; i++) {
            if (keys[i].indexOf(prefix) === 0 && map[keys[i]]) return true;
        }
        return false;
    }

    function pruneMvpBookmarksByMembership(membershipProjection) {
        if (!mvpBookmarks || mvpBookmarks.length === 0) return false;
        var before = mvpBookmarks.length;
        var activeSentIdx = (typeof window.getActiveCardSentenceIdx === 'function') ? window.getActiveCardSentenceIdx() : null;
        var isOverview = (activeSentIdx === 0);
        var occMap = (membershipProjection && membershipProjection.occurrences) || {};
        var ovMap = (membershipProjection && membershipProjection.overview_selections) || {};
        mvpBookmarks = mvpBookmarks.filter(function(b) {
            if (!b || !b.srcSpan) return false;
            var td = (typeof window.findTokenData === 'function') ? window.findTokenData(b.srcSpan) : null;
            if (!td) return true;
            var atomics = (td.atomic_row_ids !== undefined && td.atomic_row_ids !== null) ? td.atomic_row_ids : (td.row_ids || []);
            if (atomics.length === 0) return true;
            var sIdx = td.sentence_idx != null ? td.sentence_idx : b.srcSpan.getAttribute('data-sentence-idx');
            var tOrd = td.token_order != null ? td.token_order : b.srcSpan.getAttribute('data-token-order');
            if (sIdx == null || tOrd == null || String(sIdx) === '' || String(tOrd) === '') return true;
            var key = Number(sIdx) + ':' + Number(tOrd);
            return isCoordSelectedInMap(isOverview ? ovMap : occMap, key);
        });
        if (mvpBookmarks.length !== before) {
            refreshBookmarkClasses();
            return true;
        }
        return false;
    }
    window.pruneMvpBookmarksByMembership = pruneMvpBookmarksByMembership;

    function sourceSpanIsRendered(span) {
        for (var element = span; element; element = element.parentElement) {
            if (element.hidden || element.style.display === 'none') return false;
        }
        return true;
    }

    function wireMvpEvents() {
        if (!mvpHighlightEnabled) return;
        var ensureIndex = function() {
            if (!isMvpIndexBuilt) buildLcIndex();
        };
        var handleMouseOver = /** @this {HTMLElement} */ function() {
            if (window.__selectableTextMode) return;
            ensureIndex();
            addClass(this, 'hl-mvp-hover');
            var idxStr = this.getAttribute('data-mvp-idx');
            var isSource = (this.getAttribute('data-mvp-type') === 'source');
            var targetSpan = null;
            if (idxStr !== null && idxStr !== '') {
                var idx = parseInt(String(idxStr), 10);
                var targetIdx = getTargetIdx(idx, isSource);
                targetSpan = isSource ? transSpansArray[targetIdx] : sourceSpansArray[targetIdx];
                if (targetSpan) addClass(targetSpan, 'hl-mvp-hover');
            }
            var srcSpan = isSource ? this : resolveMvpSourceSpan(this);
            var rowId = resolveMvpTableRowId(srcSpan);
            if (rowId !== null && rowId !== undefined && rowId !== '') {
                var tr = (document.querySelector('#lemma-table tbody tr[data-row-id="' + rowId + '"]'));
                if (tr) addClass(tr, 'hl-mvp-hover');
            }
            if (window.AppState && window.AppState.highlightSameLemma && srcSpan) {
                var canon = resolveCanonicalSpanTokens(srcSpan);
                var targetLemmas = {};
                if (canon.lemma) targetLemmas[canon.lemma] = true;
                if (canon.clean) targetLemmas[canon.clean] = true;
                var allWords = (document.querySelectorAll('#source-container span.word'));
                for (var w = 0; w < allWords.length; w++) {
                    var otherSpan = allWords[w];
                    if (otherSpan === srcSpan || isPrimaryActiveWordSpan(otherSpan) || !sourceSpanIsRendered(otherSpan)) continue;
                    var otherCanon = resolveCanonicalSpanTokens(otherSpan);
                    if ((otherCanon.lemma && targetLemmas[otherCanon.lemma]) || (otherCanon.clean && targetLemmas[otherCanon.clean])) {
                        addClass(otherSpan, 'lemma-peer-highlight');
                    }
                }
            }
        };
        var handleMouseOut = /** @this {HTMLElement} */ function() {
            ensureIndex();
            removeClass(this, 'hl-mvp-hover');
            var idxStr = this.getAttribute('data-mvp-idx');
            var isSource = (this.getAttribute('data-mvp-type') === 'source');
            if (idxStr !== null && idxStr !== '') {
                var idx = parseInt(String(idxStr), 10);
                var targetIdx = getTargetIdx(idx, isSource);
                var targetSpan = isSource ? transSpansArray[targetIdx] : sourceSpansArray[targetIdx];
                if (targetSpan) removeClass(targetSpan, 'hl-mvp-hover');
            }
            var srcSpan = isSource ? this : resolveMvpSourceSpan(this);
            var rowId = resolveMvpTableRowId(srcSpan);
            if (rowId !== null && rowId !== undefined && rowId !== '') {
                var tr = (document.querySelector('#lemma-table tbody tr[data-row-id="' + rowId + '"]'));
                if (tr) removeClass(tr, 'hl-mvp-hover');
            }
            if (window.__selectableTextMode) {
                var staleHovers = document.querySelectorAll('.hl-mvp-hover');
                for (var sh = 0; sh < staleHovers.length; sh++) {
                    removeClass(staleHovers[sh], 'hl-mvp-hover');
                }
            }
            if (window.AppState && window.AppState.highlightSameLemma) {
                if (typeof window.updateBidirectionalHighlights === 'function') {
                    window.updateBidirectionalHighlights();
                } else {
                    var peers = (document.querySelectorAll('#source-container span.word.lemma-peer-highlight'));
                    for (var p = 0; p < peers.length; p++) {
                        removeClass(peers[p], 'lemma-peer-highlight');
                    }
                }
            }
        };
        var handleClick = /** @param {MouseEvent} e @this {HTMLElement} */ function(e) {
            if (window.__selectableTextMode) return;
            if (!workspaceCommandsReady()) return;
            ensureIndex();
            e = (e || window.event);
            var btn = (e.button !== undefined) ? e.button : e.which;
            if (btn !== 0 && btn !== 1) return;
            var isSource = (this.getAttribute('data-mvp-type') === 'source');
            if (isSource) return;

            var idxStr = this.getAttribute('data-mvp-idx');
            if (idxStr === null || idxStr === '') return;
            var idx = parseInt(String(idxStr), 10);
            var bKey = 't' + idxStr;
            var bIdx = -1;
            for (var i = 0; i < mvpBookmarks.length; i++) {
                if (mvpBookmarks[i].srcSpan === this || mvpBookmarks[i].transSpan === this || mvpBookmarks[i].idx === bKey) { bIdx = i; break; }
            }
            if (bIdx !== -1) {
                var entry = mvpBookmarks[bIdx];
                if (entry.srcSpan) removeClass(entry.srcSpan, 'hl-mvp-hover');
                if (entry.transSpan) removeClass(entry.transSpan, 'hl-mvp-hover');
                var sSpan = entry.srcSpan || null;
                if (sSpan && typeof window.findTokenData === 'function') {
                    var sTd = window.findTokenData(sSpan);
                    if (sTd) {
                        var sRowIds = (sTd.atomic_row_ids !== undefined && sTd.atomic_row_ids !== null)
                            ? sTd.atomic_row_ids.slice()
                            : ((sTd.row_ids && sTd.row_ids.slice) ? sTd.row_ids.slice() : []);
                        var vIdxsToRemove = {};
                        if (sTd.visual_idx !== undefined && sTd.visual_idx !== null) {
                            vIdxsToRemove[String(sTd.visual_idx)] = true;
                        }
                        if (typeof window.removeTokenFromActiveSelections === 'function') window.removeTokenFromActiveSelections(sSpan);
                        sRowIds.forEach(function(id) {
                            var stillNeeded = (typeof window.isRowStillNeededByOtherActiveTokens === 'function') &&
                                window.isRowStillNeededByOtherActiveTokens(String(id), vIdxsToRemove);
                            if (!stillNeeded) window.toggleRowSelection(id, false);
                        });
                        window.syncSelectionsToCardsAndState();
                        if (typeof window.updateRowStyles === 'function') window.updateRowStyles();
                        if (typeof window.updateBidirectionalHighlights === 'function') window.updateBidirectionalHighlights();
                        if (typeof window.notifyAHKSelection === 'function') window.notifyAHKSelection();
                    }
                }
                mvpBookmarks.splice(bIdx, 1);
            } else {
                var targetIdx = getTargetIdx(idx, false);
                var srcSpan = sourceSpansArray[targetIdx] || null;
                var transSpan = transSpansArray[idx] || this;
                while (mvpBookmarks.length >= mvpN) {
                    var oldest = (mvpBookmarks.shift());
                    if (oldest.srcSpan) removeClass(oldest.srcSpan, 'hl-mvp-hover');
                    if (oldest.transSpan) removeClass(oldest.transSpan, 'hl-mvp-hover');
                }
                var slot = mvpRainbowMode ? pickNextRainbowSlot(mvpBookmarks, mvpN) : 0;
                mvpBookmarks.push({ idx: bKey, srcSpan: srcSpan, transSpan: transSpan, slot: slot });
                if (srcSpan && typeof window.findTokenData === 'function') {
                    var sTd = window.findTokenData(srcSpan);
                    if (sTd) {
                        var sRowIds = (sTd.atomic_row_ids !== undefined && sTd.atomic_row_ids !== null)
                            ? sTd.atomic_row_ids.slice()
                            : ((sTd.row_ids && sTd.row_ids.slice) ? sTd.row_ids.slice() : []);
                        if (typeof window.addTokenToActiveSelections === 'function') window.addTokenToActiveSelections(srcSpan);
                        sRowIds.forEach(function(id) { window.toggleRowSelection(id, true); });
                        window.syncSelectionsToCardsAndState();
                        if (typeof window.updateRowStyles === 'function') window.updateRowStyles();
                        if (typeof window.updateBidirectionalHighlights === 'function') window.updateBidirectionalHighlights();
                        if (typeof window.notifyAHKSelection === 'function') window.notifyAHKSelection();
                    }
                }
            }
            refreshBookmarkClasses();
        };

        var sc = document.getElementById('source-container');
        if (sc) {
            var srcSpans = sc.getElementsByTagName('span');
            for (var i = 0; i < srcSpans.length; i++) {
                var span = srcSpans[i];
                if (span.classList && span.classList.contains('word')) {
                    if (span.getAttribute('data-mvp-wired')) continue;
                    span.setAttribute('data-mvp-wired', '1');
                    addEvent(span, 'mouseover', handleMouseOver);
                    addEvent(span, 'mouseout', handleMouseOut);
                }
            }
        }
        var tc = document.getElementById('translation-container');
        if (tc) {
            var transSpans = tc.getElementsByTagName('span');
            for (var j = 0; j < transSpans.length; j++) {
                var span = transSpans[j];
                if (span.classList && (span.classList.contains('hl-mvp') || span.classList.contains('word'))) {
                    if (span.getAttribute('data-mvp-wired')) continue;
                    span.setAttribute('data-mvp-wired', '1');
                    addEvent(span, 'mouseover', handleMouseOver);
                    addEvent(span, 'mouseout', handleMouseOut);
                    addEvent(span, 'click', handleClick);
                }
            }
        }
    }
    window.wireMvpEvents = wireMvpEvents;

    /** @param {HTMLElement} span */
    function isTokenPinnedInMVP(span) {
        if (!span || !mvpBookmarks || mvpBookmarks.length === 0) return false;
        for (var i = 0; i < mvpBookmarks.length; i++) {
            if (mvpBookmarks[i].srcSpan === span || mvpBookmarks[i].transSpan === span) return true;
        }
        if (typeof window.findRelatedTokenSpans === 'function') {
            var rel = window.findRelatedTokenSpans(span);
            for (var r = 0; r < rel.length; r++) {
                for (var i = 0; i < mvpBookmarks.length; i++) {
                    if (mvpBookmarks[i].srcSpan === rel[r] || mvpBookmarks[i].transSpan === rel[r]) return true;
                }
            }
        }
        return false;
    }

    /** @param {HTMLElement} span */
    function unpinTokenFromMVP(span) {
        if (!span || !mvpBookmarks || mvpBookmarks.length === 0) return false;
        var targets = [span];
        if (typeof window.findRelatedTokenSpans === 'function') {
            targets = targets.concat(window.findRelatedTokenSpans(span));
        }
        var removed = false;
        for (var i = mvpBookmarks.length - 1; i >= 0; i--) {
            var b = mvpBookmarks[i];
            if ((b.srcSpan && targets.indexOf(b.srcSpan) !== -1) || (b.transSpan && targets.indexOf(b.transSpan) !== -1)) {
                if (b.srcSpan) removeClass(b.srcSpan, 'hl-mvp-hover');
                if (b.transSpan) removeClass(b.transSpan, 'hl-mvp-hover');
                mvpBookmarks.splice(i, 1);
                removed = true;
            }
        }
        if (removed) {
            refreshBookmarkClasses();
        }
        return removed;
    }

    /** @param {HTMLElement} span */
    function pinTokenToMVP(span) {
        if (!span || !mvpHighlightEnabled) return false;
        if (!isMvpIndexBuilt) buildLcIndex();
        var idxStr = span.getAttribute('data-mvp-idx');
        if (idxStr === null || idxStr === '') return false;
        var idx = parseInt(String(idxStr), 10);
        var isSource = (span.getAttribute('data-mvp-type') === 'source');
        var bKey = (isSource ? 's' : 't') + idxStr;

        for (var i = 0; i < mvpBookmarks.length; i++) {
            if (mvpBookmarks[i].srcSpan === span || mvpBookmarks[i].transSpan === span || mvpBookmarks[i].idx === bKey) {
                return false;
            }
        }
        if (typeof window.findRelatedTokenSpans === 'function') {
            var related = window.findRelatedTokenSpans(span);
            for (var r = 0; r < related.length; r++) {
                for (var i = 0; i < mvpBookmarks.length; i++) {
                    if (mvpBookmarks[i].srcSpan === related[r] || mvpBookmarks[i].transSpan === related[r]) return false;
                }
            }
        }

        var targetIdx = getTargetIdx(idx, isSource);
        var srcSpan = isSource ? sourceSpansArray[idx] : sourceSpansArray[targetIdx];
        var transSpan = isSource ? transSpansArray[targetIdx] : transSpansArray[idx];

        while (mvpBookmarks.length >= mvpN) {
            var oldest = (mvpBookmarks.shift());
            if (oldest.srcSpan) removeClass(oldest.srcSpan, 'hl-mvp-hover');
            if (oldest.transSpan) removeClass(oldest.transSpan, 'hl-mvp-hover');
        }

        var slot = mvpRainbowMode ? pickNextRainbowSlot(mvpBookmarks, mvpN) : 0;

        mvpBookmarks.push({ idx: bKey, srcSpan: srcSpan, transSpan: transSpan, slot: slot });
        refreshBookmarkClasses();
        return true;
    }

    window.isTokenPinnedInMVP = isTokenPinnedInMVP;
    window.unpinTokenFromMVP = unpinTokenFromMVP;
    window.pinTokenToMVP = pinTokenToMVP;

    window.clearMVPBookmarks = function() {
        var cleared = false;
        if (mvpBookmarks && mvpBookmarks.length > 0) {
            cleared = true;
            for (var i = 0; i < mvpBookmarks.length; i++) {
                var entry = mvpBookmarks[i];
                if (entry.srcSpan && isAttached(entry.srcSpan)) {
                    removeClass(entry.srcSpan, 'hl-mvp-hover');
                }
                if (entry.transSpan && isAttached(entry.transSpan)) {
                    removeClass(entry.transSpan, 'hl-mvp-hover');
                }
            }
            mvpBookmarks = [];
            refreshBookmarkClasses();
        }
        return cleared;
    };

    window.getBookmarkIndices = function() {
        var indices = [];
        if (mvpBookmarks) {
            for (var i = 0; i < mvpBookmarks.length; i++) {
                indices.push(mvpBookmarks[i].idx);
            }
        }
        return indices.join(',');
    };

    window.restoreBookmarksByIndices = function(indicesStr) {
        mvpBookmarks = [];
        if (!indicesStr) {
            refreshBookmarkClasses();
            return;
        }
        var indices = indicesStr.split(',');
        if (!isMvpIndexBuilt) buildLcIndex();
        for (var i = 0; i < indices.length; i++) {
            var bKey = indices[i];
            if (bKey === '') continue;
            var prefix = bKey.charAt(0);
            var idx, isSource;
            if (prefix === 's' || prefix === 't') {
                idx = parseInt(String(bKey.substring(1)), 10);
                isSource = (prefix === 's');
            } else {
                idx = parseInt(String(bKey), 10);
                isSource = true;
            }
            var targetIdx = getTargetIdx(idx, isSource);
            var srcSpan = isSource ? sourceSpansArray[idx] : sourceSpansArray[targetIdx];
            var transSpan = isSource ? transSpansArray[targetIdx] : transSpansArray[idx];
            var slot = 0;
            if (mvpRainbowMode) {
                var usedSlots = {};
                for (var m = 0; m < mvpBookmarks.length; m++) {
                    if (mvpBookmarks[m].slot !== undefined) {
                        usedSlots[mvpBookmarks[m].slot] = true;
                    }
                }
                for (var s = 0; s < mvpN; s++) {
                    if (!usedSlots[s]) {
                        slot = s;
                        break;
                    }
                }
            }
            mvpBookmarks.push({ idx: bKey, srcSpan: srcSpan, transSpan: transSpan, slot: slot });
        }
        refreshBookmarkClasses();
    };

    window.__selectableTextMode = false;
    window.__persistentSelectableMode = false;

    window.setSelectableTextMode = function(active, isPersistent) {
        if (isPersistent !== undefined) {
            window.__persistentSelectableMode = !!isPersistent;
        }
        window.__selectableTextMode = !!active;
        if (active) {
            if (document.body && document.body.classList) document.body.classList.add('text-selection-mode-active');
        } else {
            if (document.body && document.body.classList) document.body.classList.remove('text-selection-mode-active');
        }
    };

    addEvent(window, 'keydown', function(e) {
        e = (e || window.event);
        if (e.key === 'Alt' || e.keyCode === 18) {
            if (!window.__selectableTextMode) {
                window.setSelectableTextMode(true, false);
            }
        }
    });

    addEvent(window, 'keyup', function(e) {
        e = (e || window.event);
        if (e.key === 'Alt' || e.keyCode === 18) {
            if (!window.__persistentSelectableMode) {
                window.setSelectableTextMode(false, false);
            }
        }
    });

    addEvent(window, 'blur', function() {
        if (!window.__persistentSelectableMode) {
            window.setSelectableTextMode(false, false);
        }
    });

    window.rebindMVPBookmarks = function() {
        tokenizeTranslation();
        buildLcIndex();
        wireMvpEvents();
        if (mvpBookmarks && mvpBookmarks.length > 0) {
            for (var i = 0; i < mvpBookmarks.length; i++) {
                var entry = mvpBookmarks[i];
                var bKey = entry.idx;
                if (!bKey) continue;
                var prefix = bKey.charAt(0);
                var idx, isSource;
                if (prefix === 's' || prefix === 't') {
                    idx = parseInt(String(bKey.substring(1)), 10);
                    isSource = (prefix === 's');
                } else {
                    idx = parseInt(String(bKey), 10);
                    isSource = true;
                }
                var targetIdx = getTargetIdx(idx, isSource);
                entry.srcSpan = isSource ? sourceSpansArray[idx] : sourceSpansArray[targetIdx];
                entry.transSpan = isSource ? transSpansArray[targetIdx] : transSpansArray[idx];
            }
            refreshBookmarkClasses();
        }
    };

    var isInitialized = false;
    function init() {
        if (isInitialized) return;
        isInitialized = true;
        document.documentElement.style.minHeight = '';
        if (window.invalidateStreamMembership) window.invalidateStreamMembership();
        window.__deskInstanceId = (window.__deskInstanceId || 0) + 1;
        var myDeskInstanceId = window.__deskInstanceId;

        function isActiveDeskInstance() {
            return !window.__deskInstanceId || myDeskInstanceId === window.__deskInstanceId;
        }
        checkAhkHost();
        if (window.SourceViewer && typeof window.SourceViewer.mount === 'function') {
            window.SourceViewer.mount('#source-container');
        }
        if (window.TranslationView && typeof window.TranslationView.mount === 'function') {
            window.TranslationView.mount('#translation-container');
        }
        if (window.LemmaTable && typeof window.LemmaTable.mount === 'function') {
            window.LemmaTable.mount('#lemma-table');
        }
        if (typeof hydrateSession === 'function') {
            hydrateSession(true);
        }
        syncActionToolbarHeight();
        addEvent(window, 'resize', function() {
            if (isActiveDeskInstance()) syncActionToolbarHeight();
        });

         var tableRows = [];
         var selectedRowIdsMap = {};
         var selectedOrphanWordIdxsMap = {};
         var initialHighlights = {};
        var hasHighlightCol = false;
         var lastClickedRowId = null;
         var focusedRowId = null;
         var deltas = [];
         var acknowledgedValues = {};
        var membershipRevision = 0;
         var historyStack = [];
        var historyIndex = -1;
         var touchedCells = {};
         var lastClickedCell = null;
         var lastHoveredCell = null;
        var isDragSelecting = false;
        var dragStartX = 0;
        var dragStartY = 0;
        var dragStartRowId = null;
        var dragLastRowId = null;
        var dragStartVisualIdx = -1;
        var dragLastVisualIdx = -1;
        var lastClickedVisualIdx = -1;
        var isShiftClick = false;
        var isCtrlKey = false;
         var mousedownTargetRow = null;
        var dragSelectMode = true;
        var isTokenDragSelecting = false;
        var tokenDragMode = true;
        var dragOccurred = false;
        var justFinishedDrag = false;
        var tokenDragStartIdx = -1;
        var tokenDragLastIdx = -1;
         var initialSelectedMap = null;
         var hasInteractiveFocus = false;
         var initialActiveTokenSelections = null;
         var initialOrphanWordIdxsMap = null;
         var mousedownTargetSpan = null;
        var isRmbDragFlipping = false;
        var rmbFlipMode = true;
         var initialFlippedMap = null;

        var POS_DISPLAY_ORDER_MAP = getConfiguredPosDisplayOrder();
        window.POS_DISPLAY_ORDER_MAP = POS_DISPLAY_ORDER_MAP;
         var tokenMap = [];
        var tokenMapEl = (document.getElementById('token-map'));
        if (tokenMapEl) {
            try {
                var jsonStr = tokenMapEl.text || tokenMapEl.textContent || tokenMapEl.innerHTML || "[]";
                tokenMap = JSON.parse(jsonStr);
            } catch(e) {
                console.error("[Init] Malformed #token-map JSON:", e);
                throw e;
            }
        }

        var isProgressive = false;
        var progEl = document.getElementById('display-mode');
        if (progEl && String(progEl.textContent || progEl.innerText || '').trim() === 'progressive') {
            isProgressive = true;
        }

        var initialSameLemma = (window.__CONFIG__ && window.__CONFIG__.highlight_same_lemma) ? true : false;
        var initialFilterSelectedOnly = !!(window.__CONFIG__ && window.__CONFIG__.filter_selected_only);

        var existingState = window.AppState || {rows: {}, selectedOccurrences: {}, overviewSelections: {}, activeTokenSelections: []};
        window.AppState = existingState;
        if (!existingState.rows) existingState.rows = {};
        existingState.selectedOccurrences = {};
        existingState.overviewSelections = {};
        var selectionCards = document.getElementById('sentence-cards');
        var initialCards = selectionCards ? JSON.parse(selectionCards.textContent || '[]') : [];
        initialCards.forEach(function(card) {
            var isOvCard = Number(card.sentence_idx) === 0;
            (card.words || []).forEach(function(word) {
                if (String(word.selected) !== '1') return;
                var keys = getWordOccurrenceKeys(word, card);
                keys.forEach(function(k) {
                    if (isOvCard) existingState.overviewSelections[k] = true;
                    else existingState.selectedOccurrences[k] = true;
                });
            });
        });
        existingState.activeTokenSelections = [];
        existingState.highlightSameLemma = initialSameLemma;
        if (existingState.sourceText === undefined) existingState.sourceText = null;
        if (existingState.translatedText === undefined) existingState.translatedText = null;
        if (existingState.textTranslationStatus === undefined) existingState.textTranslationStatus = null;
        if (existingState.textTranslationFailed === undefined) existingState.textTranslationFailed = false;
        if (existingState.textProvenance === undefined) existingState.textProvenance = null;
        if (existingState.stage === undefined) existingState.stage = null;
        if (existingState.isFinished === undefined) existingState.isFinished = false;
        existingState.filterSelectedOnly = initialFilterSelectedOnly;
        function extractTranslationFromSentences(sentences) {
            if (!sentences) return '';
            var items = [];
            if (Array.isArray(sentences)) {
                sentences.forEach(function(item, pos) {
                    if (typeof item === 'string') {
                        items.push({ idx: pos + 1, text: item.trim() });
                    } else if (item && typeof item === 'object') {
                        var sIdx = item.sentence_index !== undefined && item.sentence_index !== null ? Number(item.sentence_index) : (pos + 1);
                        var rawVal = item.sentence_destination !== undefined ? item.sentence_destination : item.translation;
                        items.push({ idx: isNaN(sIdx) ? (pos + 1) : sIdx, text: String(rawVal || '').trim() });
                    }
                });
            } else if (typeof sentences === 'object') {
                Object.keys(sentences).forEach(function(key) {
                    if (key === 'PADDED' || key === 'FULL_TEXT') return;
                    var num = parseInt(key, 10);
                    if (isNaN(num)) return;
                    var entry = sentences[key];
                    var val = typeof entry === 'string' ? entry : ((entry && (entry.sentence_destination || entry.translation)) || '');
                    items.push({ idx: num, text: String(val || '').trim() });
                });
            }
            items.sort(function(a, b) { return a.idx - b.idx; });
            var valid = [];
            for (var i = 0; i < items.length; i++) {
                var txt = items[i].text;
                if (txt && !isStoredTranslationFailure(txt)) {
                    valid.push(txt);
                }
            }
            return valid.join('\n');
        }
        existingState.applyDeltas = function(data) {
            if (data && data.shared_selection && window.applySharedSelection) {
                var isInitSync = Boolean(data._fromInitialSync || data.type === 'snapshot');
                window.applySharedSelection(data.shared_selection, { fromInitialSync: isInitSync });
            }
                if (!data) return;

                var isTerminal = (data.stage === 'finished' || data.status === 'failed' || data.status === 'partial_persisted');
                if (isTerminal) {
                    window.AppState.isFinished = true;
                    if (document.body) {
                        document.body.setAttribute('data-worker-status', 'finished');
                    }
                }

                if (data.stage) {
                    window.AppState.stage = data.stage;
                }
                var rawProv = data.provider || data.provider_name || data.active_provider;
                var rawTextProv = data.active_text_provider || data.activeTextProvider;
                var rawLemmaProv = data.active_lemma_provider || data.activeLemmaProvider;
                if (data.status) {
                    if (!rawTextProv && (data.status.active_text_provider || data.status.activeTextProvider)) {
                        rawTextProv = data.status.active_text_provider || data.status.activeTextProvider;
                    }
                    if (!rawLemmaProv && (data.status.active_lemma_provider || data.status.activeLemmaProvider)) {
                        rawLemmaProv = data.status.active_lemma_provider || data.status.activeLemmaProvider;
                    }
                    if (!rawProv && (data.status.active_provider || data.status.activeProvider)) {
                        rawProv = data.status.active_provider || data.status.activeProvider;
                    }
                }
                if (typeof window.updateActiveProvider === 'function') {
                    if (rawTextProv) window.updateActiveProvider('text', rawTextProv);
                    if (rawLemmaProv) window.updateActiveProvider('lemma', rawLemmaProv);
                    if (rawProv && !rawTextProv && !rawLemmaProv) window.updateActiveProvider(null, rawProv);
                } else if (rawProv) {
                    var provStr = String(rawProv).trim();
                    if (provStr.indexOf('live:') === 0) {
                        provStr = provStr.substring(5).trim();
                    }
                    if (provStr && provStr.toLowerCase() !== 'default') {
                        var pLower = provStr.toLowerCase();
                        var capProv = pLower.charAt(0).toUpperCase() + pLower.slice(1);
                        if (pLower === 'deepl') capProv = 'DeepL';
                        else if (pLower === 'intellifiller') capProv = 'IntelliFiller';
                        var label = capProv + '...';
                        var skels = (document.querySelectorAll('.skeleton-loader'));
                        for (var ski = 0; ski < skels.length; ski++) {
                            var skEl = skels[ski];
                            skEl.textContent = label;
                            skEl.setAttribute('title', String(label));
                            skEl.setAttribute('data-tooltip', String(capProv));
                        }
                    }
                }
                if (data.textTranslationStatus !== undefined) {
                    window.AppState.textTranslationStatus = data.textTranslationStatus;
                } else if (data.text_translation_status !== undefined) {
                    window.AppState.textTranslationStatus = data.text_translation_status;
                }
                if (data.textTranslationFailed !== undefined) {
                    window.AppState.textTranslationFailed = Boolean(data.textTranslationFailed);
                } else if (data.text_translation_failed !== undefined) {
                    window.AppState.textTranslationFailed = Boolean(data.text_translation_failed);
                } else if (window.AppState.textTranslationStatus === 'failed') {
                    window.AppState.textTranslationFailed = true;
                }

                var incomingTextProv = data.textProvenance !== undefined ? data.textProvenance : (data.text_provenance !== undefined ? data.text_provenance : (data.provenance !== undefined ? data.provenance : undefined));
                if (incomingTextProv !== undefined && incomingTextProv !== null) {
                    var currentTextProv = window.AppState.textProvenance;
                    var isCurrentLive = currentTextProv && typeof currentTextProv === 'string' && currentTextProv.indexOf('live:') === 0;
                    if (!(isCurrentLive && incomingTextProv === 'cached:sqlite')) {
                        window.AppState.textProvenance = incomingTextProv;
                    }
                }

                var updated = false;

                var src = (data.sourceText !== undefined && data.sourceText !== "") ? data.sourceText : ((data.source_text !== undefined && data.source_text !== "") ? data.source_text : null);
                if (src !== null) {
                    window.AppState.sourceText = src;

                }

                var trans = (data.translatedText !== undefined && data.translatedText !== "") ? data.translatedText : ((data.translated_text !== undefined && data.translated_text !== "") ? data.translated_text : ((data.Translation !== undefined && data.Translation !== "") ? data.Translation : null));
                if (trans === null && data.rows && data.rows["0"]) {
                    var r0 = data.rows["0"];
                    if (r0.Translation) trans = r0.Translation;
                    else if (r0.SentenceDestination) trans = r0.SentenceDestination;
                    else if (r0.sentence_destination) trans = r0.sentence_destination;
                }
                if (trans === null && data.sentences) {
                    var derivedTrans = extractTranslationFromSentences(data.sentences);
                    if (derivedTrans) trans = derivedTrans;
                }
                if (trans !== null) {
                    window.AppState.translatedText = trans;
                    if (window.AppView.renderTranslatedText(data.stage)) updated = true;
                } else if (document.getElementById('translation-container') && ( (requireElement('translation-container').querySelector('[data-pending="true"]')) || window.AppState.textTranslationFailed || data.stage === 'translated_text' || isTerminal)) {
                    if (window.AppView.renderTranslatedText(data.stage)) updated = true;
                }

                if (data.sentences && window.WorkspaceTabs && window.WorkspaceTabs.updateSentences) {
                    window.WorkspaceTabs.updateSentences(data.sentences);
                }

                var incomingRowProv = data.row_provenances || data.rowProvenances;
                if (incomingRowProv) {
                    for (var rKey in incomingRowProv) {
                        if (incomingRowProv.hasOwnProperty(rKey)) {
                            var pVal = incomingRowProv[rKey];
                            if (!window.AppState.rows[rKey]) window.AppState.rows[rKey] = {};
                            window.AppState.rows[rKey].provenance = pVal;
                        }
                    }
                }

                var rowsData = null;
                if (data.rows) {
                    rowsData = data.rows;
                } else if (data.stage) {
                    rowsData = data.rows;
                } else {
                    rowsData = data;
                }

                if (rowsData) {
                    rowsData = normalizeLegacyRowDeltas(rowsData, data);
                    for (var rowId in rowsData) {
                        if (rowsData.hasOwnProperty(rowId)) {
                            if (!window.AppState.rows[rowId]) window.AppState.rows[rowId] = {};
                            var delta = rowsData[rowId];
                            Object.assign(window.AppState.rows[rowId], delta);
                            if (delta.provenance) {
                                window.AppState.rows[rowId].provenance = delta.provenance;
                            } else if (delta._provenance) {
                                window.AppState.rows[rowId].provenance = delta._provenance;
                            } else if (delta.transProvenance) {
                                window.AppState.rows[rowId].provenance = delta.transProvenance;
                            }
                        }
                    }
                    var projectionRows = indexProjectionRows();
                    for (var rowId in rowsData) {
                        if (rowsData.hasOwnProperty(rowId)) {
                            if (window.AppView.renderRow(rowId, data.stage, projectionRows)) {
                                updated = true;
                            }
                        }
                    }
                }
                /** @param {Record<string,VocabularyRow>} rowsData @param {UpdatePayload} rawPayload */
                function applyCardProgressiveUpdate(rowsData, rawPayload) {
                    if (!rowsData) return;
                    var wCards = (window.WorkspaceTabs && typeof window.WorkspaceTabs.getCards === 'function')
                        ? window.WorkspaceTabs.getCards()
                        : (typeof getCardModels === 'function' ? getCardModels() : null);
                    if (!wCards || wCards.length === 0) return;
                    var deltasByOccurrence = {};
                    var deltasByComposite = {};
                    var deltasByRowId = {};
                    for (var rk in rowsData) {
                        if (rowsData.hasOwnProperty(rk)) {
                            var d = rowsData[rk];
                            if (d) {
                                if (Number(d.sentence_idx) > 0 && d.token_order !== undefined) {
                                    var dOccKey = String(d.sentence_idx) + ':' + String(d.token_order);
                                    if (!Object.prototype.hasOwnProperty.call(deltasByOccurrence, dOccKey)) {
                                        deltasByOccurrence[dOccKey] = [];
                                    }
                                    deltasByOccurrence[dOccKey].push(d);
                                    deltasByComposite[dOccKey + ':' + String(rk)] = d;
                                    if (d.row_id !== undefined && d.row_id !== null && String(d.row_id) !== "") {
                                        deltasByComposite[dOccKey + ':' + String(d.row_id)] = d;
                                    }
                                }
                                if (d.row_id !== undefined && d.row_id !== null && String(d.row_id) !== "") {
                                    deltasByRowId[String(d.row_id)] = d;
                                }
                                deltasByRowId[String(rk)] = d;
                            }
                        }
                    }
                    var activeCard = (window.WorkspaceTabs && typeof window.WorkspaceTabs.getActiveCard === 'function')
                        ? window.WorkspaceTabs.getActiveCard()
                        : null;
                    var activeSentIdx = (activeCard && activeCard.sentence_idx !== undefined && activeCard.sentence_idx !== null)
                        ? String(activeCard.sentence_idx)
                        : null;
                    var isGlobalUpdate = isGlobalCardUpdate(rawPayload);
                    for (var wc = 0; wc < wCards.length; wc++) {
                        var cardObj = wCards[wc];
                        var cardSentIdx = (cardObj && cardObj.sentence_idx !== undefined && cardObj.sentence_idx !== null)
                            ? String(cardObj.sentence_idx)
                            : (cardObj && cardObj.index !== undefined ? String(cardObj.index) : String(wc));
                        if (!isGlobalUpdate && activeSentIdx !== null && activeSentIdx !== "0" && cardSentIdx !== "0" && cardSentIdx !== activeSentIdx) {
                            continue;
                        }
                        var cardWords = cardObj.words;
                        if (cardWords) {
                            var cardOccCounts = {};
                            for (var cc = 0; cc < cardWords.length; cc++) {
                                var countW = cardWords[cc];
                                if (Number(countW.sentence_idx) > 0) {
                                    var countOccKey = String(countW.sentence_idx) + ':' + String(countW.token_order);
                                    cardOccCounts[countOccKey] = (cardOccCounts[countOccKey] || 0) + 1;
                                }
                            }
                            for (var ww = 0; ww < cardWords.length; ww++) {
                                var cw = cardWords[ww];
                                var matchingDelta = null;
                                if (Number(cw.sentence_idx) > 0) {
                                    var cwOccKey = String(cw.sentence_idx) + ':' + String(cw.token_order);
                                    matchingDelta = deltasByComposite[cwOccKey + ':' + String(cw.row_id)] || null;
                                    if (!matchingDelta) {
                                        var occCandidates = deltasByOccurrence[cwOccKey] || [];
                                        if ((cardOccCounts[cwOccKey] || 0) <= 1 && occCandidates.length === 1) {
                                            matchingDelta = occCandidates[0];
                                        } else if (occCandidates.length > 0 && cw.lemma) {
                                            var cwLemNorm = String(cw.lemma).trim().toLowerCase();
                                            var lemMatches = occCandidates.filter(function(candD) {
                                                return candD.lemma && String(candD.lemma).trim().toLowerCase() === cwLemNorm;
                                            });
                                            if (lemMatches.length === 1) matchingDelta = lemMatches[0];
                                        }
                                    }
                                } else {
                                    matchingDelta = deltasByRowId[String(cw.row_id)] || null;
                                }
                                var legacyDelta = deltasByRowId[String(cw.row_id)];
                                if (!matchingDelta && legacyDelta && !(Number(legacyDelta.sentence_idx) > 0)) matchingDelta = legacyDelta;
                                if (matchingDelta) {
                                    var cwMutated = false;
                                    var mTrans = (matchingDelta.trans !== undefined && matchingDelta.trans !== "") ? matchingDelta.trans : ((matchingDelta.WordDestination !== undefined && matchingDelta.WordDestination !== "") ? matchingDelta.WordDestination : matchingDelta.word_translation);
                                    if (mTrans !== undefined && mTrans !== "") {
                                        if (isStoredTranslationFailure(mTrans)) {
                                            if (!cw.is_pending && (!cw.translation || String(cw.translation).indexOf('skeleton-loader') === -1)) {
                                                if (!window.AppState || !window.AppState.isFinished) {
                                                    var failLemmaProv = (typeof window.getLemmaBaseProvider === 'function') ? window.getLemmaBaseProvider() : 'google';
                                                    cw.is_pending = true;
                                                    cw.pending_provider = failLemmaProv;
                                                    cw.translation = '';
                                                    cwMutated = true;
                                                } else if (cw.translation !== '') {
                                                    cw.is_pending = false;
                                                    cw.translation = '';
                                                    cwMutated = true;
                                                }
                                            }
                                        } else if (cw.translation !== mTrans || cw.is_pending) {
                                            cw.translation = mTrans;
                                            cw.is_pending = false;
                                            cw.pending_provider = null;
                                            cwMutated = true;
                                        }
                                    }
                                    if (matchingDelta.lemma && cw.lemma !== matchingDelta.lemma) {
                                        cw.lemma = matchingDelta.lemma;
                                        cwMutated = true;
                                    }
                                    if (matchingDelta.ipa !== undefined && matchingDelta.ipa !== "" && (cw.ipa !== matchingDelta.ipa || cw.is_ipa_pending)) {
                                        cw.ipa = matchingDelta.ipa;
                                        cw.is_ipa_pending = false;
                                        cwMutated = true;
                                    }
                                    var mMorph = (matchingDelta.morph !== undefined && matchingDelta.morph !== "") ? matchingDelta.morph : ((matchingDelta.morphology !== undefined && matchingDelta.morphology !== "") ? matchingDelta.morphology : matchingDelta.WordSourceMorphologyAI);
                                    if (mMorph !== undefined && mMorph !== "" && (cw.morphology !== mMorph || cw.is_morph_pending)) {
                                        cw.morphology = mMorph;
                                        cw.is_morph_pending = false;
                                        cwMutated = true;
                                    }
                                    var nextPos = matchingDelta.pos !== undefined ? matchingDelta.pos : matchingDelta.WordSourcePOS;
                                    if (nextPos !== undefined && cw.pos !== nextPos) {
                                        cw.pos = nextPos;
                                        cwMutated = true;
                                    }
                                    var nextGender = matchingDelta.gender !== undefined ? matchingDelta.gender : matchingDelta.WordSourceGender;
                                    if (nextGender !== undefined && cw.gender !== nextGender) {
                                        cw.gender = nextGender;
                                        cwMutated = true;
                                    }
                                    var newProv = (matchingDelta.provenance !== undefined && matchingDelta.provenance !== null && String(matchingDelta.provenance).trim() !== "") ? matchingDelta.provenance : (cw.provenance || (window.AppState && window.AppState.rows && ((cw.row_id !== undefined && window.AppState.rows[String(cw.row_id)] && window.AppState.rows[String(cw.row_id)].provenance) || (!(Number(cw.sentence_idx) > 0) && cw.token_order !== undefined && window.AppState.rows[String(cw.token_order)] && window.AppState.rows[String(cw.token_order)].provenance))) || "");
                                    if (newProv && cw.provenance !== newProv) {
                                        cw.provenance = newProv;
                                        cwMutated = true;
                                    }
                                    if (cwMutated) {
                                        cw.row_html = null;
                                    }
                                }
                                if (cw.all_row_ids && cw.all_row_ids.length > 1) {
                                    var anyOverlap = false;
                                    for (var chk = 0; chk < cw.all_row_ids.length; chk++) {
                                        if (deltasByRowId.hasOwnProperty(String(cw.all_row_ids[chk]))) {
                                            anyOverlap = true;
                                            break;
                                        }
                                    }
                                    if (anyOverlap) {
                                        var rolledTrans = [];
                                        var parentLem = (cw.lemma || '').trim().toLowerCase();
                                        for (var aidx = 0; aidx < cw.all_row_ids.length; aidx++) {
                                            var subId = String(cw.all_row_ids[aidx]);
                                            var subDelta = deltasByRowId[subId];
                                            var subState = (window.AppState && window.AppState.rows) ? window.AppState.rows[subId] : null;
                                            var subLem = ((subDelta && subDelta.lemma) || (subState && subState.lemma) || '').trim().toLowerCase();
                                            if (subLem && parentLem && subLem !== parentLem) {
                                                continue;
                                            }
                                             var subTr = "";
                                            if (subDelta) {
                                                subTr = (subDelta.trans !== undefined && subDelta.trans !== "") ? subDelta.trans : ((subDelta.WordDestination !== undefined && subDelta.WordDestination !== "") ? subDelta.WordDestination : subDelta.word_translation);
                                            }
                                            if (!subTr && subState) {
                                                subTr = (subState.trans !== undefined && subState.trans !== "") ? subState.trans : ((subState.WordDestination !== undefined && subState.WordDestination !== "") ? subState.WordDestination : subState.word_translation);
                                            }
                                            if (!subTr) {
                                                for (var oc = 0; oc < wCards.length; oc++) {
                                                    var oWords = wCards[oc].words;
                                                    if (oWords) {
                                                        for (var ow = 0; ow < oWords.length; ow++) {
                                                            if (String(oWords[ow].row_id) === subId && oWords[ow].translation) {
                                                                subTr = oWords[ow].translation;
                                                                break;
                                                            }
                                                        }
                                                    }
                                                    if (subTr) break;
                                                }
                                            }
                                            if (subTr && !isUnfinishedTranslationValue(subTr) && subTr !== '-' && subTr !== '--') {
                                                if (rolledTrans.indexOf(subTr) === -1) rolledTrans.push(subTr);
                                            }
                                        }
                                        if (rolledTrans.length > 0) {
                                            cw.translation = rolledTrans.join(', ');
                                            cw.row_html = null;
                                        }
                                    }
                                }
                            }
                        }
                    }
                    if (window.WorkspaceTabs && typeof window.WorkspaceTabs.rebindActiveTab === 'function') {
                        window.WorkspaceTabs.rebindActiveTab();
                    }
                }
                window.applyCardProgressiveUpdate = applyCardProgressiveUpdate;
                applyCardProgressiveUpdate(rowsData, data);
                function resolveSkeletonCellColumn(td) {
                    if (!td) return 'other';
                    var colAttr = String(td.getAttribute('data-col') || '').trim().toLowerCase();
                    var transCfg = String(getConfiguredTransColName() || 'WordDestination').trim().toLowerCase();
                    if (td.classList.contains('col-translation') || colAttr === transCfg || colAttr === 'worddestination' || colAttr === 'word_translation') {
                        return 'translation';
                    }
                    if (td.classList.contains('col-ipa') || colAttr === 'wordsourceipa' || colAttr === 'wordsourceipaai' || colAttr === 'ipa') {
                        return 'ipa';
                    }
                    if (td.classList.contains('col-morphology') || colAttr === 'wordsourcemorphologyai' || colAttr === 'wordsourcemorphology' || colAttr === 'morphology' || colAttr === 'morph') {
                        return 'morphology';
                    }
                    return 'other';
                }
                function extractRowFieldForColumn(rState, colKind) {
                    if (!rState) return '';
                    if (colKind === 'translation') {
                        var rawTrans = rState.trans || rState.WordDestination || rState.word_translation || '';
                        return (rawTrans && !isUnfinishedTranslationValue(rawTrans)) ? String(rawTrans) : '';
                    }
                    if (colKind === 'ipa') {
                        return String(rState.ipa || rState.WordSourceIPA || '');
                    }
                    if (colKind === 'morphology') {
                        return String(rState.morphology || rState.morph || rState.WordSourceMorphologyAI || '');
                    }
                    return '';
                }
                function clearSettledCellMetadata(td, cellDiv) {
                    if (td) {
                        td.removeAttribute('title');
                        td.removeAttribute('data-provenance');
                        td.removeAttribute('data-orig-html');
                        td.removeAttribute('data-orig-title');
                    }
                    if (cellDiv && cellDiv !== td) {
                        cellDiv.removeAttribute('title');
                        cellDiv.removeAttribute('data-provenance');
                        cellDiv.removeAttribute('data-orig-title');
                    }
                }
                function applySettledCellMetadata(td, cellDiv, colKind, value, provenance) {
                    if (value && String(value) !== '') {
                        var cleanVal = String(value);
                        if (typeof setCellText === 'function') setCellText(cellDiv, cleanVal);
                        else cellDiv.textContent = cleanVal;
                        var escapedVal = escapeHtml(cleanVal);
                        if (td) td.setAttribute('data-orig-html', escapedVal);
                        if (colKind === 'translation') {
                            var provStr = provenance ? String(provenance) : '';
                            if (provStr) {
                                if (td) td.setAttribute('data-provenance', provStr);
                                if (cellDiv && cellDiv !== td) cellDiv.setAttribute('data-provenance', provStr);
                            } else {
                                if (td) td.removeAttribute('data-provenance');
                                if (cellDiv && cellDiv !== td) cellDiv.removeAttribute('data-provenance');
                            }
                            var tip = formatTranslationCellTooltip(cleanVal, provStr || null);
                            if (tip) {
                                if (td) { td.setAttribute('title', String(tip)); td.setAttribute('data-orig-title', String(tip)); }
                                if (cellDiv && cellDiv !== td) { cellDiv.setAttribute('title', String(tip)); cellDiv.setAttribute('data-orig-title', String(tip)); }
                            } else {
                                if (td) { td.removeAttribute('title'); td.removeAttribute('data-orig-title'); }
                                if (cellDiv && cellDiv !== td) { cellDiv.removeAttribute('title'); cellDiv.removeAttribute('data-orig-title'); }
                            }
                        } else {
                            if (td) {
                                td.removeAttribute('data-provenance');
                                td.setAttribute('title', cleanVal);
                                td.setAttribute('data-orig-title', cleanVal);
                            }
                            if (cellDiv && cellDiv !== td) {
                                cellDiv.removeAttribute('data-provenance');
                                cellDiv.setAttribute('title', cleanVal);
                                cellDiv.setAttribute('data-orig-title', cleanVal);
                            }
                        }
                    } else {
                        cellDiv.innerHTML = '';
                        clearSettledCellMetadata(td, cellDiv);
                    }
                }
                function settleTerminalCellSkeleton(skel) {
                    var td = skel.closest ? skel.closest('td') : (function(node) {
                        while (node && node.nodeName !== 'TD') { node = node.parentElement; }
                        return node;
                    })(skel);
                    if (td && (td.classList.contains('editing') || td.classList.contains('dirty'))) return false;
                    skel.classList.remove('skeleton-loader');
                    skel.removeAttribute('data-pending');
                    var p = skel.parentNode;
                    var tr = td ? td.parentElement : (skel.closest ? skel.closest('tr') : null);
                    var trSentIdx = tr ? tr.getAttribute('data-sentence-idx') : null;
                    var cleanupRowId = tr ? (tr.getAttribute('data-row-id') || tr.getAttribute('data-token-order')) : null;
                    if (cleanupRowId !== null && cleanupRowId !== undefined && td) {
                        var skelTarget = (p && p.classList && p.classList.contains('scrollable-cell')) ? p : (td.querySelector('.scrollable-cell') || td);
                        var rStateS = window.AppState.rows[cleanupRowId];
                        if (rStateS && Number(trSentIdx) > 0 && Number(rStateS.sentence_idx) > 0 && String(rStateS.sentence_idx) !== String(trSentIdx)) {
                            rStateS = null;
                        }
                        var colKind = resolveSkeletonCellColumn(td);
                        var fieldVal = extractRowFieldForColumn(rStateS, colKind);
                        var fieldProv = (colKind === 'translation' && rStateS) ? (rStateS.provenance || rStateS._provenance || rStateS.transProvenance || '') : '';
                        applySettledCellMetadata(td, skelTarget, colKind, fieldVal, fieldProv);
                        return true;
                    }
                    if (skel.parentNode) skel.parentNode.removeChild(skel);
                    return true;
                }
                if (window.AppState.isFinished) {
                    window.SourceViewer.project({sourceText: window.AppState.sourceText || ''}, {payload: {}});
                    var skels = (document.querySelectorAll('td .skeleton-loader, #translation-container .skeleton-loader, #source-container .skeleton-loader, .skeleton-loader[data-pending="true"], [data-pending="true"]'));
                    if (skels.length > 0) {
                        for (var i = 0; i < skels.length; i++) {
                            var skel = skels[i];
                            if (isTextRegionNode(skel)) continue;
                            if (settleTerminalCellSkeleton(skel)) updated = true;
                        }
                    }

                    // Comprehensive scan for any remaining blank/empty translation cells across all table rows:
                    var allRows = (document.querySelectorAll('tr[data-row-id]'));
                    for (var r = 0; r < allRows.length; r++) {
                        var rowEl = allRows[r];
                        var rId = rowEl.getAttribute('data-row-id') || rowEl.getAttribute('data-token-order');
                        var tOrd = rowEl.getAttribute('data-token-order');
                        var rowSentIdx = rowEl.getAttribute('data-sentence-idx');
                        var transTd = findSemanticCell(rowEl, 'col-translation', getConfiguredTransColName(), ['WordDestination', 'word_translation']);
                        if (transTd && rId !== null && rId !== undefined) {
                            var transDiv = (transTd.querySelector('.scrollable-cell')) || transTd;
                            var transContent = (transDiv.textContent || transDiv.innerText || "").trim();
                            var rState = window.AppState.rows[rId] || (!(Number(rowSentIdx) > 0) && tOrd ? window.AppState.rows[tOrd] : null);
                            if (rState && Number(rowSentIdx) > 0 && Number(rState.sentence_idx) > 0 && String(rState.sentence_idx) !== String(rowSentIdx)) {
                                rState = null;
                            }
                            if (!transContent || transContent === '...' || transContent === 'Loading...' ||  (transDiv.querySelector('.skeleton-loader'))) {
                                if (!transTd.classList.contains('editing') && !transTd.classList.contains('dirty')) {
                                    var rTrans = extractRowFieldForColumn(rState, 'translation');
                                    var rProv = rState ? (rState.provenance || rState._provenance || rState.transProvenance) : null;
                                    applySettledCellMetadata(transTd, transDiv, 'translation', rTrans, rProv);
                                }
                                updated = true;
                            } else {
                                var rProv = rState ? (rState.provenance || rState._provenance || rState.transProvenance) : null;
                                if (rProv && !transTd.classList.contains('dirty') && !transTd.classList.contains('editing')) {
                                    if (! (transDiv.querySelector('.skeleton-loader'))) {
                                        transTd.setAttribute('data-provenance', String(rProv));
                                        var pTitle = formatTranslationCellTooltip(transDiv.textContent || transTd.textContent, rProv);
                                        if (pTitle) {
                                            transTd.setAttribute('title', String(pTitle));
                                            if (transDiv !== transTd) {
                                                transDiv.setAttribute('data-provenance', String(rProv));
                                                transDiv.setAttribute('title', String(pTitle));
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }

                if (updated) {
                    if (window.rebindMVPBookmarks) window.rebindMVPBookmarks();

                    if (typeof applyOccurrenceView === 'function') {
                        applyOccurrenceView();
                    } else if (typeof window.applyOccurrenceView === 'function') {
                        window.applyOccurrenceView();
                    }
                    if (typeof updateBidirectionalHighlights === 'function') {
                        updateBidirectionalHighlights();
                    } else if (typeof window.updateBidirectionalHighlights === 'function') {
                        window.updateBidirectionalHighlights();
                    }

                    if (window.forceRepaint) window.forceRepaint();
                }

                // Signal AHK only after all rendering is complete so that "Ready"
                // in the window title reflects the window being fully populated.
                if (isTerminal && window.ahkCall) {
                    try {
                        window.ahkCall('finished', '');
                    } catch(e) {
                        // Non-fatal: AHK host bridge may be absent or already closing during terminal notification.
                        console.debug("[AHK] Host finished notification unavailable:", e);
                    }
                }
            };

        /** @param {HTMLElement} el @param {string} text */
        function setCellText(el, text) {
            if (!el) return;
            el.innerHTML = text ? String(text).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;") : "";
        }

        window.AppView = {
            renderTranslatedText: function(globalStage) {
                var container = document.getElementById('translation-container');
                if (!container) return false;
                synchronizeOverviewTranslation();
                if (activeSentenceTranslation()) {
                    window.WorkspaceTabs.updateActiveTabTranslation();
                    return false;
                }
                return projectGlobalTranslation(container, globalStage);
            },
            renderRow: /** @param {number|string} rowId @param {string=} globalStage @param {Record<string, Record<string, HTMLElement>>=} projectionRows */ function(rowId, globalStage, projectionRows) {
                 var targetVal;
                var updated = false;
                var rowData = window.AppState.rows[rowId];
                if (!rowData) return false;
                var proj = projectionRows || indexProjectionRows();
                var appRowsIndex = proj._appRowsIndex || (proj._appRowsIndex = buildAppRowsCoordIndex());
                var tr = resolveProjectionRow(proj, rowId, rowData);
                if (!tr) return false;
                if (rowData.occurrence_data) {
                    tr.setAttribute('data-occ', JSON.stringify(rowData.occurrence_data));
                }
                var tds = tr.getElementsByTagName('td');
                var infCell = findSemanticCell(tr, 'col-inflected', getConfiguredInflectedColName(), ['WordSourceInflectedForm', 'inflected']);
                var lemCell = findSemanticCell(tr, 'col-lemma', getConfiguredLemmaColName(), ['WordSource', 'lemma']);
                var transTd = findSemanticCell(tr, 'col-translation', getConfiguredTransColName(), ['WordDestination', 'word_translation']);
                var ipaCell = findSemanticCell(tr, 'col-ipa', '', ['WordSourceIPA', 'WordSourceIpaAI', 'WordSourceIpa', 'ipa']);
                var morphCell = findSemanticCell(tr, 'col-morphology', '', ['WordSourceMorphologyAI', 'WordSourceMorphology', 'morphology']);
                if (tds.length >= 1) {
                    if (infCell && !infCell.classList.contains('dirty') && rowData.hasOwnProperty('inflected') && rowData.inflected !== undefined && rowData.inflected !== "") {
                        var div = (infCell.querySelector('.scrollable-cell'));
                        var val = rowData.inflected || "";
                        var oldVal = div ? div.textContent : (infCell.classList.contains('editing') ? null : infCell.textContent);
                        var existingTitle = infCell.getAttribute('data-orig-title') || infCell.getAttribute('title') || (div ? (div.getAttribute('data-orig-title') || div.getAttribute('title')) : '');
                        var sentText = rowData.sentence_source || rowData.SentenceSource || (window.AppState ? window.AppState.sourceText : "") || (document.getElementById('source-container') ? requireElement('source-container').textContent : "");
                        var infTip = rowData.inflected_tooltip || ((oldVal === val && existingTitle) ? existingTitle : formatInflectedTooltip(sentText || '', val, rowData.token_order || rowId, rowData.lemma || ''));
                        var unrolledHtml = val ? String(val).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;") : "";
                        infCell.setAttribute('data-orig-html', String(unrolledHtml));
                        if (infTip) {
                            infCell.setAttribute('data-orig-title', String(infTip));
                            if (div && div !== infCell) div.setAttribute('data-orig-title', String(infTip));
                            infCell.setAttribute('title', String(infTip));
                            if (div) div.setAttribute('title', String(infTip));
                        } else {
                            infCell.removeAttribute('data-orig-title');
                            if (div && div !== infCell) div.removeAttribute('data-orig-title');
                            infCell.removeAttribute('title');
                            if (div) div.removeAttribute('title');
                        }
                        if (oldVal !== val) {
                            if (div) setCellText(div, val);
                            else if (!infCell.classList.contains('editing')) setCellText(infCell, val);
                            updated = true;
                        }
                    }
                    if (lemCell && !lemCell.classList.contains('dirty') && rowData.hasOwnProperty('lemma') && rowData.lemma !== undefined) {
                        var div = (lemCell.querySelector('.scrollable-cell'));
                        var val = rowData.lemma || "";
                        if (globalStage === 'translated_lemmas' || globalStage === 'translated' || globalStage === 'finished') {
                            if (div) setCellText(div, val);
                            else if (!lemCell.classList.contains('editing')) setCellText(lemCell, val);
                            updated = true;
                        } else {
                            var oldVal = div ? div.textContent : (lemCell.classList.contains('editing') ? null : lemCell.textContent);
                            if (oldVal !== val) {
                                if (div) setCellText(div, val);
                                else if (!lemCell.classList.contains('editing')) setCellText(lemCell, val);
                                updated = true;
                            }
                        }
                        var activeLang = (typeof getSessionLang === 'function' ? getSessionLang() : '') || (window.AppConfig ? window.AppConfig.language : '');
                        var rawG = rowData.gender !== undefined ? rowData.gender : (rowData.WordSourceGender || "");
                        var curPosCell = findSemanticCell(tr, 'col-pos', '', ['WordSourcePOS', 'WordSourcePos', 'pos']);
                        var rawPos = rowData.pos !== undefined ? rowData.pos : (rowData.WordSourcePOS !== undefined ? rowData.WordSourcePOS : (rowData.WordSourcePos !== undefined ? rowData.WordSourcePos : (curPosCell ? (curPosCell.textContent || "").trim() : "")));
                        var lemTip = formatLemmaTooltip(val, rawG, activeLang, rawPos);
                        if (lemTip) {
                            lemCell.setAttribute('title', String(lemTip));
                            if (div && div !== lemCell) div.setAttribute('title', String(lemTip));
                        } else {
                            lemCell.removeAttribute('title');
                            if (div && div !== lemCell) div.removeAttribute('title');
                        }
                        var curGenderCell = findSemanticCell(tr, 'col-gender', '', ['WordSourceGender', 'gender']);
                        if (curGenderCell) {
                            var curGenVal = rawG || (curGenderCell.textContent || "").trim();
                            var curProv = rowData.provenance || rowData._provenance || rowData.transProvenance;
                            if (!curProv) {
                                var curTransCell = findSemanticCell(tr, 'col-translation', getConfiguredTransColName(), ['WordDestination', 'word_translation']);
                                if (curTransCell) curProv = curTransCell.getAttribute('data-provenance') || undefined;
                            }
                            var updatedGenTip = formatGenderTooltip(curGenVal, val, curProv);
                            if (updatedGenTip) curGenderCell.setAttribute('title', String(updatedGenTip));
                            else curGenderCell.removeAttribute('title');
                        }
                    }
                    var hasTransProp = rowData.hasOwnProperty('trans') || rowData.hasOwnProperty('WordDestination') || rowData.hasOwnProperty('word_translation');
                    var rowProv = rowData.provenance || rowData._provenance || rowData.transProvenance || findRowProvenanceFallback(rowData, appRowsIndex);
                    /** @param {string} effectiveVal */
                    function applyCellProvenance(effectiveVal) {
                        if (!transTd) return;
                        var existingProv = transTd.getAttribute('data-provenance') || ( (transTd.querySelector('.scrollable-cell')) ?  (transTd.querySelector('.scrollable-cell')).getAttribute('data-provenance') : null);
                        var effProv = rowProv || existingProv || null;
                        var transTip = formatTranslationCellTooltip(effectiveVal, effProv);
                        if (effProv && effectiveVal && effectiveVal.indexOf('skeleton-loader') === -1) {
                            transTd.setAttribute('data-provenance', String(effProv));
                            if (transTip) transTd.setAttribute('title', String(transTip));
                            else transTd.removeAttribute('title');
                            var scrollDiv = (transTd.querySelector('.scrollable-cell'));
                            if (scrollDiv) {
                                scrollDiv.setAttribute('data-provenance', String(effProv));
                                if (transTip) scrollDiv.setAttribute('title', String(transTip));
                                else scrollDiv.removeAttribute('title');
                            }
                        } else if (transTip) {
                            transTd.removeAttribute('data-provenance');
                            transTd.setAttribute('title', String(transTip));
                            var scrollDiv = (transTd.querySelector('.scrollable-cell'));
                            if (scrollDiv) {
                                scrollDiv.removeAttribute('data-provenance');
                                scrollDiv.setAttribute('title', String(transTip));
                            }
                        } else {
                            transTd.removeAttribute('data-provenance');
                            transTd.removeAttribute('title');
                            var scrollDiv = (transTd.querySelector('.scrollable-cell'));
                            if (scrollDiv) {
                                scrollDiv.removeAttribute('data-provenance');
                                scrollDiv.removeAttribute('title');
                            }
                        }
                    }
                    if (transTd && !transTd.classList.contains('dirty') && !transTd.classList.contains('editing') && hasTransProp) {
                        var div = (transTd.querySelector('.scrollable-cell')) || transTd;
                        var val = (rowData.trans !== undefined && rowData.trans !== "") ? rowData.trans : ((rowData.WordDestination !== undefined && rowData.WordDestination !== "") ? rowData.WordDestination : ((rowData.word_translation !== undefined) ? rowData.word_translation : (rowData.trans || "")));
                        var allRowIdsAttr = tr.getAttribute('data-all-row-ids');
                        if (allRowIdsAttr) {
                            var midParts = allRowIdsAttr.split(',').map(function(s) { return s.trim(); }).filter(Boolean);
                            if (midParts.length > 1) {
                                var rolledTrans = [];
                                var parentLem = (rowData.lemma || (lemCell ? lemCell.textContent : '') || '').trim().toLowerCase();
                                for (var mp = 0; mp < midParts.length; mp++) {
                                    var mRow = window.AppState.rows[midParts[mp]];
                                    if (mRow) {
                                        var mLem = (mRow.lemma || '').trim().toLowerCase();
                                        if (mLem && parentLem && mLem !== parentLem) {
                                            continue;
                                        }
                                        var mTr = (mRow.trans !== undefined && mRow.trans !== "") ? mRow.trans : ((mRow.WordDestination !== undefined && mRow.WordDestination !== "") ? mRow.WordDestination : mRow.word_translation);
                                        if (mTr && !isUnfinishedTranslationValue(mTr) && mTr !== '-' && mTr !== '--') {
                                            if (rolledTrans.indexOf(mTr) === -1) rolledTrans.push(mTr);
                                        }
                                    }
                                }
                                if (rolledTrans.length > 0) {
                                    val = rolledTrans.join(', ');
                                }
                            }
                        }
                        var hasSkeleton = (div.querySelector('.skeleton-loader')) !== null;
                        var isTerm = (globalStage === 'finished' || window.AppState.isFinished);
                        if (hasSkeleton && val === "" && !isTerm) {
                            // Skeletons remain active until real translations arrive or terminal stage
                        } else if (val !== "" || globalStage === 'translated' || globalStage === 'translated_words' || globalStage === 'translated_lemmas' || isTerm) {
                            var oldVal = transTd.classList.contains('editing') ? null : div.textContent;
                            targetVal = val;
                            if (isTerm && targetVal === "" && window.AppState.lastError && oldVal && oldVal.indexOf('skeleton-loader') === -1) {
                                targetVal = oldVal;
                            }
                            if (targetVal === "" && isTerm) {
                                if (!transTd.classList.contains('editing')) div.textContent = "";
                                applyCellProvenance("");
                            } else {
                                if (!transTd.classList.contains('editing')) setCellText(div, targetVal);
                                applyCellProvenance(targetVal);
                            }
                            updated = true;
                        } else {
                            var oldVal = transTd.classList.contains('editing') ? null : div.textContent;
                            var shouldUpdate = (oldVal !== val) || hasSkeleton;
                            if (shouldUpdate) {
                                if (val === "" && isTerm) {
                                    if (!transTd.classList.contains('editing')) div.textContent = "";
                                    applyCellProvenance("");
                                    updated = true;
                                } else if (val !== "") {
                                    if (!transTd.classList.contains('editing')) setCellText(div, val);
                                    applyCellProvenance(val);
                                    updated = true;
                                }
                            } else if (val !== "" && !transTd.classList.contains('editing')) {
                                applyCellProvenance(val);
                            }
                        }
                        if (transTd) {
                            var unrolledTrans = ((typeof targetVal !== 'undefined' && targetVal !== undefined) ? targetVal : val) || "";
                            if (unrolledTrans && unrolledTrans.indexOf('skeleton-loader') === -1) {
                                var unrolledTransHtml = escapeHtml(unrolledTrans);
                                transTd.setAttribute('data-orig-html', String(unrolledTransHtml));
                                var curTransTip = transTd.getAttribute('title') || (div ? div.getAttribute('title') : '');
                                if (curTransTip) {
                                    transTd.setAttribute('data-orig-title', String(curTransTip));
                                    if (div && div !== transTd) div.setAttribute('data-orig-title', String(curTransTip));
                                } else {
                                    transTd.removeAttribute('data-orig-title');
                                    if (div && div !== transTd) div.removeAttribute('data-orig-title');
                                }
                            } else if (unrolledTrans === "" && isTerm) {
                                transTd.removeAttribute('data-orig-html');
                                transTd.removeAttribute('data-orig-title');
                                transTd.removeAttribute('data-provenance');
                                transTd.removeAttribute('title');
                                if (div && div !== transTd) {
                                    div.removeAttribute('data-orig-title');
                                    div.removeAttribute('data-provenance');
                                    div.removeAttribute('title');
                                }
                            }
                        }
                    } else if (transTd && !transTd.classList.contains('dirty') && !transTd.classList.contains('editing')) {
                        var div = (transTd.querySelector('.scrollable-cell')) || transTd;
                        var curText = (div.textContent || '').trim();
                        if (curText && curText !== '...' && curText !== 'Loading...' && ! (div.querySelector('.skeleton-loader'))) {
                            applyCellProvenance(curText);
                        }
                    }
                    if (ipaCell && !ipaCell.classList.contains('dirty') && rowData.hasOwnProperty('ipa') && rowData.ipa !== undefined) {
                        var div = (ipaCell.querySelector('.scrollable-cell')) || ipaCell;
                        var val = rowData.ipa || "";
                        var hasSkeleton = (div.querySelector('.skeleton-loader')) !== null;
                        var isTerm = (globalStage === 'finished' || window.AppState.isFinished);
                        if (hasSkeleton && val === "" && !isTerm) {
                            // Skeletons remain active until real translations arrive or terminal stage
                        } else if (globalStage === 'translated_words' || isTerm) {
                            if (!ipaCell.classList.contains('editing')) setCellText(div, val);
                            ipaCell.removeAttribute('data-provenance');
                            if (div && div !== ipaCell) div.removeAttribute('data-provenance');
                            if (val && val.indexOf('skeleton-loader') === -1) {
                                ipaCell.setAttribute('title', String(val));
                                ipaCell.setAttribute('data-orig-html', escapeHtml(String(val)));
                                ipaCell.setAttribute('data-orig-title', String(val));
                                if (div && div !== ipaCell) {
                                    div.setAttribute('title', String(val));
                                    div.setAttribute('data-orig-title', String(val));
                                }
                            } else {
                                ipaCell.removeAttribute('title');
                                ipaCell.removeAttribute('data-orig-html');
                                ipaCell.removeAttribute('data-orig-title');
                                if (div && div !== ipaCell) {
                                    div.removeAttribute('title');
                                    div.removeAttribute('data-orig-title');
                                }
                            }
                            updated = true;
                        } else if (val !== "") {
                            var oldVal = ipaCell.classList.contains('editing') ? null : div.textContent;
                            if (oldVal !== val || hasSkeleton) {
                                if (!ipaCell.classList.contains('editing')) setCellText(div, val);
                                ipaCell.removeAttribute('data-provenance');
                                if (div && div !== ipaCell) div.removeAttribute('data-provenance');
                                if (val.indexOf('skeleton-loader') === -1) {
                                    ipaCell.setAttribute('title', String(val));
                                    ipaCell.setAttribute('data-orig-html', escapeHtml(String(val)));
                                    ipaCell.setAttribute('data-orig-title', String(val));
                                    if (div && div !== ipaCell) {
                                        div.setAttribute('title', String(val));
                                        div.setAttribute('data-orig-title', String(val));
                                    }
                                } else {
                                    ipaCell.removeAttribute('title');
                                    ipaCell.removeAttribute('data-orig-html');
                                    ipaCell.removeAttribute('data-orig-title');
                                    if (div && div !== ipaCell) {
                                        div.removeAttribute('title');
                                        div.removeAttribute('data-orig-title');
                                    }
                                }
                                updated = true;
                            }
                        } else {
                            ipaCell.removeAttribute('title');
                            ipaCell.removeAttribute('data-provenance');
                            ipaCell.removeAttribute('data-orig-html');
                            ipaCell.removeAttribute('data-orig-title');
                            if (div && div !== ipaCell) {
                                div.removeAttribute('title');
                                div.removeAttribute('data-provenance');
                                div.removeAttribute('data-orig-title');
                            }
                        }
                    }
                    if (morphCell && !morphCell.classList.contains('dirty') && (rowData.hasOwnProperty('morph') || rowData.hasOwnProperty('morphology') || rowData.hasOwnProperty('WordSourceMorphologyAI')) && (rowData.morph !== undefined || rowData.morphology !== undefined || rowData.WordSourceMorphologyAI !== undefined)) {
                        var div = (morphCell.querySelector('.scrollable-cell')) || morphCell;
                        var val = (rowData.morph !== undefined && rowData.morph !== "") ? rowData.morph : ((rowData.morphology !== undefined && rowData.morphology !== "") ? rowData.morphology : (rowData.WordSourceMorphologyAI || ""));
                        var hasSkeleton = (div.querySelector('.skeleton-loader')) !== null;
                        var isTerm = (globalStage === 'finished' || window.AppState.isFinished);
                        if (hasSkeleton && val === "" && !isTerm) {
                            // Skeletons remain active until real translations arrive or terminal stage
                        } else if (globalStage === 'translated_words' || isTerm) {
                            if (!morphCell.classList.contains('editing')) setCellText(div, val);
                            morphCell.removeAttribute('data-provenance');
                            if (div && div !== morphCell) div.removeAttribute('data-provenance');
                            if (val) {
                                morphCell.setAttribute('title', String(val));
                                if (div && div !== morphCell) div.setAttribute('title', String(val));
                            } else {
                                morphCell.removeAttribute('title');
                                if (div && div !== morphCell) div.removeAttribute('title');
                            }
                            updated = true;
                        } else if (val !== "") {
                            var oldVal = morphCell.classList.contains('editing') ? null : div.textContent;
                            if (oldVal !== val || hasSkeleton) {
                                if (!morphCell.classList.contains('editing')) setCellText(div, val);
                                morphCell.removeAttribute('data-provenance');
                                if (div && div !== morphCell) div.removeAttribute('data-provenance');
                                morphCell.setAttribute('title', String(val));
                                if (div && div !== morphCell) div.setAttribute('title', String(val));
                                updated = true;
                            }
                        } else {
                            morphCell.removeAttribute('title');
                            morphCell.removeAttribute('data-provenance');
                            if (div && div !== morphCell) {
                                div.removeAttribute('title');
                                div.removeAttribute('data-provenance');
                            }
                        }
                        if (val) {
                            var unrolledMorphHtml = escapeHtml(String(val));
                            morphCell.setAttribute('data-orig-html', String(unrolledMorphHtml));
                            morphCell.setAttribute('data-orig-title', String(val));
                            if (div && div !== morphCell) div.setAttribute('data-orig-title', String(val));
                        } else {
                            morphCell.removeAttribute('data-orig-html');
                            morphCell.removeAttribute('data-orig-title');
                            if (div && div !== morphCell) div.removeAttribute('data-orig-title');
                        }
                    }
                    if (rowData.hasOwnProperty('classifications') && rowData.classifications !== undefined) {
                        var clsTds = tr.querySelectorAll('td[data-col]');
                        for (var class_name in rowData.classifications) {
                            if (rowData.classifications.hasOwnProperty(class_name)) {
                                var val = String(rowData.classifications[class_name] || "");
                                var cell = null;
                                for (var ci = 0; ci < clsTds.length; ci++) {
                                    if (clsTds[ci].getAttribute('data-col') === class_name) {
                                        cell = clsTds[ci];
                                        break;
                                    }
                                }
                                if (cell) {
                                    var div = (cell.querySelector('.scrollable-cell'));
                                    var target = div || cell;
                                    var displayVal = val;
                                    var spanClass = "";
                                    var colonIdx = val.indexOf(':');
                                    if (colonIdx !== -1) {
                                        var possiblePrefix = val.slice(0, colonIdx).trim();
                                        if (/^[A-Za-z0-9_-]{1,5}$/.test(possiblePrefix)) {
                                            displayVal = val.slice(colonIdx + 1).trim();
                                            spanClass = "level-" + possiblePrefix.toLowerCase();
                                        }
                                    }
                                    var existingSpan = target.querySelector('span');
                                    var sameCls = spanClass
                                        ? (existingSpan && existingSpan.className === spanClass && existingSpan.textContent === displayVal && target.childNodes.length === 1)
                                        : (!existingSpan && target.textContent === displayVal);
                                    if (!sameCls) {
                                        target.textContent = '';
                                        if (spanClass) {
                                            var levelSpan = document.createElement('span');
                                            levelSpan.className = spanClass;
                                            levelSpan.textContent = displayVal;
                                            target.appendChild(levelSpan);
                                        } else {
                                            target.textContent = displayVal;
                                        }
                                        updated = true;
                                    }
                                    var clsTip = formatClassificationTooltip(val, class_name);
                                    if (clsTip) {
                                        cell.setAttribute('title', String(clsTip));
                                    } else {
                                        cell.removeAttribute('title');
                                    }
                                }
                            }
                        }
                    }
                    var hasPosProp = rowData.hasOwnProperty('pos') || rowData.hasOwnProperty('WordSourcePOS');
                    if (hasPosProp) {
                        var posCell = (tr.querySelector('td.col-pos, td[data-col="WordSourcePOS"]'));
                        if (posCell && !posCell.classList.contains('dirty')) {
                            var div = (posCell.querySelector('.scrollable-cell')) || posCell;
                            var rawPos = (rowData.pos !== undefined && rowData.pos !== null) ? rowData.pos : (rowData.WordSourcePOS || "");
                            var normPos = rawPos;
                            if (typeof rawPos === 'string') {
                                var pClean = rawPos.trim();
                                var pUpper = pClean.toUpperCase();
                                var posMap = {
                                    "NOUN": "n.", "PROPN": "n.", "VERB": "v.", "AUX": "v.", "ADJ": "adj.",
                                    "ADV": "adv.", "ADP": "prep.", "PREP": "prep.", "PRON": "pron.",
                                    "CCONJ": "conj.", "SCONJ": "conj.", "CONJ": "conj.", "NUM": "num.",
                                    "DET": "art.", "ART": "art.", "PART": "part.", "INTJ": "intj."
                                };
                                if (posMap[pUpper]) {
                                    normPos = posMap[pUpper];
                                } else {
                                    var pLower = pClean.toLowerCase();
                                    if (pLower === "noun") normPos = "n.";
                                    else if (pLower === "verb") normPos = "v.";
                                    else if (["n.", "v.", "adj.", "adv.", "prep.", "conj.", "pron.", "art.", "num.", "part.", "intj."].indexOf(pLower) !== -1) normPos = pLower;
                                    else normPos = pClean;
                                }
                            }
                            var oldPosVal = (div.textContent || '').trim();
                            if (oldPosVal !== normPos) {
                                if (!posCell.classList.contains('editing')) setCellText(div, normPos);
                                updated = true;
                            }
                            var posTip = formatPosTooltip(rawPos || normPos);
                            if (posTip) {
                                posCell.setAttribute('title', String(posTip));
                            } else {
                                posCell.removeAttribute('title');
                            }
                            var unrolledPosHtml = normPos ? String(normPos).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;") : "";
                            posCell.setAttribute('data-orig-html', String(unrolledPosHtml));
                            if (posTip) {
                                posCell.setAttribute('data-orig-title', String(posTip));
                                if (div && div !== posCell) div.setAttribute('data-orig-title', String(posTip));
                            } else {
                                posCell.removeAttribute('data-orig-title');
                                if (div && div !== posCell) div.removeAttribute('data-orig-title');
                            }
                        }
                    }
                    var hasGenderProp = rowData.hasOwnProperty('gender') || rowData.hasOwnProperty('WordSourceGender');
                    if (hasGenderProp) {
                        var genderCell = (tr.querySelector('td.col-gender, td[data-col="WordSourceGender"]'));
                        if (genderCell && !genderCell.classList.contains('dirty')) {
                            var div = (genderCell.querySelector('.scrollable-cell')) || genderCell;
                            var rawGender = (rowData.gender !== undefined && rowData.gender !== null) ? rowData.gender : (rowData.WordSourceGender || "");
                            var targetGenderHtml = formatGenderBadge(rawGender);
                            var oldGenderHtml = div.innerHTML;
                            if (oldGenderHtml !== targetGenderHtml) {
                                if (!genderCell.classList.contains('editing')) div.innerHTML = targetGenderHtml;
                                updated = true;
                            }
                            var rowLemma = (rowData.lemma !== undefined && rowData.lemma !== null) ? rowData.lemma : (rowData.WordSource || "");
                            if (!rowLemma) {
                                var lemmaCell = (tr.querySelector('td.col-lemma, td[data-col="WordSource"]'));
                                if (lemmaCell) {
                                    var lemDiv = (lemmaCell.querySelector('.scrollable-cell')) || lemmaCell;
                                    rowLemma = (lemDiv.textContent || '').trim();
                                }
                            }
                            var effProv = rowData.provenance || rowData._provenance || rowData.transProvenance;
                            if (!effProv) {
                                var transCell = (tr.querySelector('td.col-translation, td[data-col="WordDestination"]'));
                                if (transCell) {
                                    effProv = transCell.getAttribute('data-provenance') || ( (transCell.querySelector('[data-provenance]')) ?  (transCell.querySelector('[data-provenance]')).getAttribute('data-provenance') : null) || undefined;
                                }
                            }
                            if (!effProv) {
                                effProv = findRowProvenanceFallback(rowData, appRowsIndex);
                            }
                            var genTip = formatGenderTooltip(rawGender, rowLemma, effProv);
                            if (genTip) {
                                genderCell.setAttribute('title', String(genTip));
                            } else {
                                genderCell.removeAttribute('title');
                            }
                        }
                    }
                }
                if (tr.hasAttribute('data-occ') && window.AppState && window.AppState.activeTokenSelections && window.AppState.activeTokenSelections.length > 0) {
                    if (typeof applyOccurrenceRow === 'function') {
                        applyOccurrenceRow(tr);
                    } else if (typeof window.applyOccurrenceRow === 'function') {
                        window.applyOccurrenceRow(tr);
                    }
                }
                return updated;
            }
        };

        window.receiveUpdate = function(data) {
            if (retextOperation && retextOperation.ignoreStream(data)) return;
            if (window.AppStore) window.AppStore.applyDeltas(data);
            else {
                if (!window.AppState.applyDeltas) throw new Error('Required delta merger is unavailable');
                window.AppState.applyDeltas(data);
            }
        };

        var spEl = document.getElementById('sentence-provenance');
        var initialSentenceProv = spEl ? (spEl.textContent || spEl.innerText || "").trim() : "";
        if (initialSentenceProv) {
            window.AppState.textProvenance = initialSentenceProv;
            var tcInit = document.getElementById('translation-container');
            if (tcInit) applyTextProvenance(tcInit);
        }

        function buildAppRowsCoordIndex() {
            var idx = { byCoord: {}, byComposite: {}, byProvCoord: {}, byProvComposite: {}, byProvNoSentTok: {}, byProvTok: {} };
            if (!window.AppState || !window.AppState.rows) return idx;
            for (var rk in window.AppState.rows) {
                var cand = window.AppState.rows[rk];
                if (!cand || cand.token_order === undefined || cand.token_order === null) continue;
                var tKey = String(cand.token_order);
                var hasSent = cand.sentence_idx !== undefined && cand.sentence_idx !== null && Number(cand.sentence_idx) > 0;
                var cKey = hasSent ? (String(cand.sentence_idx) + ':' + tKey) : null;
                if (cKey) {
                    if (!Object.prototype.hasOwnProperty.call(idx.byCoord, cKey)) {
                        idx.byCoord[cKey] = [];
                    }
                    idx.byCoord[cKey].push(cand);
                    idx.byComposite[cKey + ':' + String(rk)] = cand;
                    if (cand.row_id !== undefined && cand.row_id !== null && String(cand.row_id) !== '') {
                        idx.byComposite[cKey + ':' + String(cand.row_id)] = cand;
                    }
                }
                if (cand.provenance) {
                    if (cKey) {
                        idx.byProvComposite[cKey + ':' + String(rk)] = cand.provenance;
                        if (cand.row_id !== undefined && cand.row_id !== null && String(cand.row_id) !== '') {
                            idx.byProvComposite[cKey + ':' + String(cand.row_id)] = cand.provenance;
                        }
                        if (!Object.prototype.hasOwnProperty.call(idx.byProvCoord, cKey)) {
                            idx.byProvCoord[cKey] = cand.provenance;
                        }
                    } else if (!Object.prototype.hasOwnProperty.call(idx.byProvNoSentTok, tKey)) {
                        idx.byProvNoSentTok[tKey] = cand.provenance;
                    }
                    if (!Object.prototype.hasOwnProperty.call(idx.byProvTok, tKey)) {
                        idx.byProvTok[tKey] = cand.provenance;
                    }
                }
            }
            return idx;
        }

        function findRowProvenanceFallback(rowData, appRowsIndex) {
            if (!rowData || rowData.token_order === undefined || rowData.token_order === null || !window.AppState || !window.AppState.rows) {
                return undefined;
            }
            var idx = appRowsIndex || buildAppRowsCoordIndex();
            var tKey = String(rowData.token_order);
            var targetSent = (rowData.sentence_idx !== undefined && rowData.sentence_idx !== null && Number(rowData.sentence_idx) > 0)
                ? String(rowData.sentence_idx) : null;
            if (targetSent) {
                var cKey = targetSent + ':' + tKey;
                if (rowData.row_id !== undefined && rowData.row_id !== null && String(rowData.row_id) !== '') {
                    var compProvKey = cKey + ':' + String(rowData.row_id);
                    if (Object.prototype.hasOwnProperty.call(idx.byProvComposite, compProvKey)) {
                        return idx.byProvComposite[compProvKey];
                    }
                }
                var coordRows = idx.byCoord[cKey];
                if (coordRows && coordRows.length === 1 && Object.prototype.hasOwnProperty.call(idx.byProvCoord, cKey)) {
                    return idx.byProvCoord[cKey];
                }
                if ((!coordRows || coordRows.length === 0) && Object.prototype.hasOwnProperty.call(idx.byProvNoSentTok, tKey)) {
                    return idx.byProvNoSentTok[tKey];
                }
                return undefined;
            }
            return Object.prototype.hasOwnProperty.call(idx.byProvTok, tKey) ? idx.byProvTok[tKey] : undefined;
        }

        function resolveCardAppRow(word, rIdStr, tOrdStr, appRowsIndex) {
            if (!window.AppState || !window.AppState.rows) return null;
            var wSent = (word && Number(word.sentence_idx) > 0) ? String(word.sentence_idx) : null;
            if (wSent && tOrdStr) {
                var idx = appRowsIndex || buildAppRowsCoordIndex();
                var cKey = wSent + ':' + tOrdStr;
                if (rIdStr && Object.prototype.hasOwnProperty.call(idx.byComposite, cKey + ':' + rIdStr)) {
                    return idx.byComposite[cKey + ':' + rIdStr];
                }
                var byIdDirect = rIdStr ? window.AppState.rows[rIdStr] : null;
                if (byIdDirect && (!Number(byIdDirect.sentence_idx) || String(byIdDirect.sentence_idx) === wSent)) {
                    return byIdDirect;
                }
                var coordList = idx.byCoord[cKey] || [];
                if (coordList.length === 1) {
                    var onlyCand = coordList[0];
                    var onlyIdMatches = !rIdStr || onlyCand.row_id === undefined || onlyCand.row_id === null || String(onlyCand.row_id) === rIdStr;
                    var onlyLemMatches = !word || !word.lemma || !onlyCand.lemma || String(onlyCand.lemma).trim().toLowerCase() === String(word.lemma).trim().toLowerCase();
                    if (onlyIdMatches || onlyLemMatches) return onlyCand;
                } else if (coordList.length > 1 && word && word.lemma) {
                    var wLemNorm = String(word.lemma).trim().toLowerCase();
                    var lemMatches = coordList.filter(function(cand) {
                        return cand.lemma && String(cand.lemma).trim().toLowerCase() === wLemNorm;
                    });
                    if (lemMatches.length === 1) return lemMatches[0];
                }
            }
            var byId = rIdStr ? window.AppState.rows[rIdStr] : null;
            if (byId) {
                if (wSent && Number(byId.sentence_idx) > 0 && String(byId.sentence_idx) !== wSent) {
                    return null;
                }
                return byId;
            }
            if (!wSent && tOrdStr) {
                var byTok = window.AppState.rows[tOrdStr];
                if (byTok && (!word || !word.lemma || !byTok.lemma || String(byTok.lemma).trim().toLowerCase() === String(word.lemma).trim().toLowerCase())) {
                    return byTok;
                }
            }
            return null;
        }

        var initRows = (document.querySelectorAll('tr[data-row-id]'));
        for (var ir = 0; ir < initRows.length; ir++) {
            var rEl = initRows[ir];
            var rId = rEl.getAttribute('data-row-id');
            var transTd = (rEl.querySelector('td.col-translation, td[data-col="WordDestination"]'));
            var rProv = transTd ? transTd.getAttribute('data-provenance') : null;
            if (rProv && rId) {
                if (!window.AppState.rows[rId]) window.AppState.rows[rId] = {};
                window.AppState.rows[rId].provenance = rProv;
            }
        }

         var _cachedSentenceCards = null;
        function getCardModels() {
            if (window.WorkspaceTabs && typeof window.WorkspaceTabs.getCards === 'function') {
                var c = window.WorkspaceTabs.getCards();
                if (c && c.length > 0) return c;
            }
            if (window._kwSentenceCards && window._kwSentenceCards.length > 0) {
                return window._kwSentenceCards;
            }
            if (_cachedSentenceCards && _cachedSentenceCards.length > 0) {
                return _cachedSentenceCards;
            }
            var scriptEl = document.getElementById('sentence-cards');
            if (scriptEl) {
                try {
                    _cachedSentenceCards = JSON.parse(scriptEl.textContent || scriptEl.innerText || '[]');
                } catch(e) {
                    console.error('[Bootstrap] Error parsing #sentence-cards JSON:', e);
                    throw e;
                }
                return _cachedSentenceCards;
            }
            return [];
        }
        window.getCardModels = getCardModels;

        function countDomTranslationFailures(isFinished, isFailed) {
            if (isFinished || isFailed) return 0;
            var failCount = 0;
            var tds = document.querySelectorAll('#lemma-table tbody td.col-translation, #lemma-table tbody td[data-col="WordDestination"]');
            var seen = [];
            for (var i = 0; i < tds.length; i++) {
                var td = tds[i];
                if (seen.indexOf(td) !== -1) continue;
                seen.push(td);
                if (td.querySelector && td.querySelector('.skeleton-loader, [data-pending="true"]')) continue;
                var raw = (td.textContent || td.innerText || '').trim();
                if (raw && isStoredTranslationFailure(raw)) failCount += 1;
            }
            return failCount;
        }

        function countPendingSkeletons() {
            var domCount = (document.querySelectorAll('.skeleton-loader, [data-pending="true"]')).length;
            var isFinished = !!(window.AppState && (window.AppState.isFinished === true || window.AppState.stage === 'finished' || (window.AppState.status && ((typeof window.AppState.status === 'object' && window.AppState.status.isFinished === true) || window.AppState.status === 'finished'))));
            var isFailed = !!(window.AppState && (window.AppState.textTranslationFailed || window.AppState.textTranslationStatus === 'failed'));
            var domFailCount = countDomTranslationFailures(isFinished, isFailed);
            var tc = document.getElementById('translation-container');
            var tcHasSkel = !!(tc && (tc.classList.contains('skeleton-loader') || tc.getAttribute('data-pending') === 'true' ||  (tc.querySelector('.skeleton-loader, [data-pending="true"]'))));
            var tcText = tc ? (tc.textContent || tc.innerText || '').trim() : '';
            var tcHasFailure = !tcHasSkel && !isFinished && !isFailed && Boolean(tcText && isStoredTranslationFailure(tcText));

            var cards = getCardModels();
            if (!cards || cards.length === 0) {
                return domCount + domFailCount + (tcHasFailure ? 1 : 0);
            }
            var count = domCount + domFailCount;
            var activeSeq = null;
            if (window.WorkspaceTabs && typeof window.WorkspaceTabs.getActiveTabSeq === 'function') {
                activeSeq = window.WorkspaceTabs.getActiveTabSeq();
            } else if (window._kwActiveTabSeq !== undefined && window._kwActiveTabSeq !== null) {
                activeSeq = window._kwActiveTabSeq;
            } else {
                var activeChip = (document.querySelector('.kw-tab-chip.active'));
                if (activeChip) {
                    var parsed = parseInt(String(activeChip.getAttribute('data-tab-seq')), 10);
                    if (!isNaN(parsed)) activeSeq = parsed;
                }
            }
            if (activeSeq === null && cards.length > 0) {
                activeSeq = (cards[0].seq_num !== undefined) ? cards[0].seq_num : 1;
            }

            for (var i = 0; i < cards.length; i++) {
                var card = cards[i];
                var isActive = (activeSeq !== null) ? (card.seq_num === activeSeq) : false;
                if (!isActive) {
                    if (card.words && card.words.length > 0) {
                        for (var w = 0; w < card.words.length; w++) {
                            var word = card.words[w];
                            var hasTransSkel = word.translation && (word.translation.indexOf('skeleton-loader') !== -1 || word.translation.indexOf('data-pending') !== -1);
                            var hasRowSkel = word.row_html && (word.row_html.indexOf('skeleton-loader') !== -1 || word.row_html.indexOf('data-pending') !== -1);
                            var hasWordFailure = !isFinished && !isFailed && isStoredTranslationFailure(word.translation);
                            if (word.is_pending || word.is_ipa_pending || word.is_morph_pending || hasTransSkel || hasRowSkel || hasWordFailure) {
                                count += 1;
                            }
                        }
                    }
                    if (card.sentence_idx > 0 && isUnfinishedTranslationValue(card.translated_text) && !isFinished && !isFailed && !window._kwWatchdogResolved) {
                        count += 1;
                    }
                } else {
                    var activeTextPending = (card.sentence_idx > 0 && isUnfinishedTranslationValue(card.translated_text)) || tcHasFailure;
                    if (activeTextPending && !isFinished && !isFailed && !window._kwWatchdogResolved && !tcHasSkel) {
                        count += 1;
                    }
                }
            }
            return count;
        }
        window.countPendingSkeletons = countPendingSkeletons;

        function hasSkeletonMarkup(val) {
            if (!val) return false;
            var s = String(val);
            return s.indexOf('skeleton-loader') !== -1 || s.indexOf('data-pending') !== -1;
        }

        function normalizeCardWordSkeleton(word, appRowsIndex) {
            var hasTransSkel = hasSkeletonMarkup(word.translation);
            var hasIpaSkel = hasSkeletonMarkup(word.ipa);
            var hasMorphSkel = hasSkeletonMarkup(word.morphology);
            var hasRowSkel = hasSkeletonMarkup(word.row_html);
            var hasPendingFlags = Boolean(word.is_pending || word.is_ipa_pending || word.is_morph_pending);
            if (!hasTransSkel && !hasIpaSkel && !hasMorphSkel && !hasRowSkel && !hasPendingFlags) return;

            word.is_pending = false;
            word.pending_provider = null;
            word.is_ipa_pending = false;
            word.is_morph_pending = false;
            word.enrich_pending_provider = null;
            word.row_html = null;

            var rIdStr = String(word.row_id !== undefined && word.row_id !== null ? word.row_id : '');
            var tOrdStr = String(word.token_order !== undefined && word.token_order !== null ? word.token_order : rIdStr);
            var appRow = resolveCardAppRow(word, rIdStr, tOrdStr, appRowsIndex);
            var resolvedTrans = appRow ? (appRow.trans !== undefined && appRow.trans !== "" ? appRow.trans : (appRow.WordDestination !== undefined && appRow.WordDestination !== "" ? appRow.WordDestination : (appRow.word_translation || ''))) : '';
            if (appRow && resolvedTrans && !isUnfinishedTranslationValue(resolvedTrans)) {
                word.translation = resolvedTrans;
            } else if (hasTransSkel || isStoredTranslationFailure(word.translation)) {
                word.translation = '';
            }
            if (appRow && appRow.ipa) {
                word.ipa = appRow.ipa;
            } else if (hasIpaSkel) {
                word.ipa = '';
            }
            var updatedMorph = appRow ? ((appRow.morphology !== undefined && appRow.morphology !== "") ? appRow.morphology : ((appRow.morph !== undefined && appRow.morph !== "") ? appRow.morph : appRow.WordSourceMorphologyAI)) : '';
            if (updatedMorph) {
                word.morphology = updatedMorph;
            } else if (hasMorphSkel) {
                word.morphology = '';
            }
            if (appRow) {
                if (appRow.lemma) word.lemma = appRow.lemma;
                if (appRow.pos !== undefined) word.pos = appRow.pos;
                else if (appRow.WordSourcePOS !== undefined) word.pos = appRow.WordSourcePOS;
                if (appRow.gender !== undefined) word.gender = appRow.gender;
                else if (appRow.WordSourceGender !== undefined) word.gender = appRow.WordSourceGender;
                if (appRow.provenance) word.provenance = appRow.provenance;
            }
        }

        /** @param {string} mode */
        function normalizeCardSkeletons(mode) {
            var cards = getCardModels();
            if (cards && cards.length > 0) {
                var appRowsIndex = buildAppRowsCoordIndex();
                for (var c = 0; c < cards.length; c++) {
                    var card = cards[c];
                    if (card.words && card.words.length > 0) {
                        for (var w = 0; w < card.words.length; w++) {
                            normalizeCardWordSkeleton(card.words[w], appRowsIndex);
                        }
                    }
                    if (card.translated_text && (hasSkeletonMarkup(card.translated_text) || isStoredTranslationFailure(card.translated_text))) {
                        card.translated_text = '';
                    }
                }
            }
            if (window.WorkspaceTabs && typeof window.WorkspaceTabs.rebindActiveTab === 'function') {
                window.WorkspaceTabs.rebindActiveTab();
            }
            if (window.WorkspaceTabs && typeof window.WorkspaceTabs.updateActiveTabTranslation === 'function') {
                window.WorkspaceTabs.updateActiveTabTranslation();
            }
        }
        window.normalizeCardSkeletons = normalizeCardSkeletons;

        var _lastEnsureRestartTime = 0;
         var _ensureDebounceTimer = null;
        var lastManualStatusAt = null;
        var statusRead = null;

        function assertCurrentStatusRead(pending) {
            if (statusRead !== pending || window.__deskInstanceId !== myDeskInstanceId || getSessionZid() !== pending.session) {
                var cancelled = new Error('Status read superseded by a save or session change');
                cancelled.name = 'StaleStatusRead';
                throw cancelled;
            }
        }

        function readSessionStatus(session, options) {
            options = options || {};
            if (statusRead && statusRead.session === session &&
                    (!options.committed || statusRead.kind === 'committed')) return statusRead.promise;
            var pending = {session: session, kind: options.committed ? 'committed' : 'cached', promise: null};
            statusRead = pending;
            pending.promise = fetchSessionStatus(session, options).then(function(response) {
                assertCurrentStatusRead(pending);
                return response;
            }, function(error) {
                assertCurrentStatusRead(pending);
                throw error;
            }).finally(function() {
                if (statusRead === pending) statusRead = null;
            });
            return pending.promise;
        }

        function initialWorkspaceBusy(data) {
            return (data.stage === 'translating' || (data.status && data.status.stage === 'translating') || data.worker_status === 'running') &&
                data.is_finished !== true && (!data.status || data.status.is_finished !== true);
        }

        function applyInitialWorkspaceStatus(response) {
            if (!response.ok) throw new Error('Initial workspace status unavailable');
            var data = response.data.data || response.data;
            if (data && typeof data === 'object') data._fromInitialSync = true;
            if (initialWorkspaceBusy(data)) window.initWatchdog();
            window.receiveUpdate(data);
        }

        function probeInitialWorkspace() {
            if (isServerDisabled() || window.WorkspaceTabs.getCards().length < 2 || window.countPendingSkeletons() !== 0) return;
            readSessionStatus(getSessionZid(), {method: 'GET'}).then(applyInitialWorkspaceStatus).catch(function(error) {
                if (error.name !== 'StaleStatusRead') console.warn('[Workspace] Initial status read failed:', error);
            });
        }

        function fetchSessionStatus(session, options) {
            options = Object.assign({}, options, {headers: backendHeaders(options && options.headers)});
            var controller = (typeof AbortController !== 'undefined') ? new AbortController() : null;
            if (controller) options.signal = controller.signal;
            var timeout;
            return new Promise(function(resolve, reject) {
                timeout = setTimeout(function() {
                    if (controller) controller.abort();
                    reject(new Error('Session status request timed out'));
                }, 4000);
                fetch(resolveBackendUrl('/session/status?zid=' + encodeURIComponent(session) +
                    (options.committed ? '&committed=1' : '')), options).then(function(response) {
                    return readJsonResponse(response, 'Session status failed');
                }).then(resolve, reject);
            }).finally(function() {
                clearTimeout(timeout);
            });
        }
        /** @param {string} reason */
        function ensureWatchdogActive(reason) {
            var isWebMode = (window.location.protocol !== 'file:') || (document.body && document.body.getAttribute('data-web-mode') === 'true');
            var sessZidEl = document.getElementById('session-zid');
            var curZid = sessZidEl ? (sessZidEl.textContent || sessZidEl.innerText || "").trim() : "";
            if (!curZid && typeof URLSearchParams === 'function') {
                var params = new URLSearchParams(window.location.search);
                curZid = params.get('session_zid') || params.get('zid') || "";
            }
            if (!curZid && document.body && document.body.getAttribute('data-zid')) {
                curZid = document.body.getAttribute('data-zid') || '';
            }
            if (!curZid && SESSION_ZID) {
                curZid = SESSION_ZID;
            }
            if (!isWebMode || !curZid) return;

            var isRunning = Boolean(window._kwSkeletonPollTimer);
            if (isRunning && !window._kwWatchdogResolved) {
                if (_ensureDebounceTimer) clearTimeout(_ensureDebounceTimer);
                _ensureDebounceTimer = setTimeout(function() {
                    _ensureDebounceTimer = null;
                    if (typeof window._kwPollSessionStatus === 'function') {
                        window._kwPollSessionStatus();
                    }
                }, 150);
                return;
            }

            var pending = (typeof window.countPendingSkeletons === 'function') ? window.countPendingSkeletons() : 0;
            if (pending === 0) return;

            var isFinished = !!(window.AppState && (window.AppState.isFinished === true || window.AppState.stage === 'finished' || (window.AppState.status && ((typeof window.AppState.status === 'object' && window.AppState.status.isFinished === true) || window.AppState.status === 'finished'))));
            if (isFinished) {
                if (typeof window.normalizeCardSkeletons === 'function') {
                    window.normalizeCardSkeletons('finished');
                }
                return;
            }

            var now = Date.now();
            if (now - _lastEnsureRestartTime < 5000) {
                return;
            }
            _lastEnsureRestartTime = now;
            if (typeof window.initWatchdog === 'function') {
                window.initWatchdog();
            }
        }
        window.ensureWatchdogActive = ensureWatchdogActive;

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

        function parseBootstrapJson(raw) {
            try { return JSON.parse(raw); }
            catch (err) {
                throwMalformedJsonError('kardenwort-bootstrap', '#kardenwort-bootstrap', err);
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

        function isSkeletonPlaceholderNode(el, hadSkeletonClass) {
            if (!el) return false;
            if (el.getAttribute && el.getAttribute('data-skeleton-placeholder') === 'true') {
                return true;
            }
            var cleaned = String(el.textContent || '').trim();
            if (!cleaned) return true;
            if (hadSkeletonClass && Object.prototype.hasOwnProperty.call(LEGACY_SKELETON_LABELS, cleaned.toLowerCase())) {
                return true;
            }
            return false;
        }

        function stripNestedSkeletonNodes(container) {
            if (!container || !container.querySelectorAll) return;
            var nested = container.querySelectorAll('.skeleton-loader, .kw-skeleton-cell, [data-pending="true"], [data-skeleton-placeholder="true"]');
            for (var n = 0; n < nested.length; n++) {
                var child = nested[n];
                if (child === container) continue;
                var childHadSkel = Boolean(child.classList && (child.classList.contains('skeleton-loader') || child.classList.contains('kw-skeleton-cell')));
                var childIsPlaceholder = isSkeletonPlaceholderNode(child, childHadSkel);
                child.classList.remove("skeleton-loader");
                child.classList.remove("kw-skeleton-cell");
                child.removeAttribute("data-pending");
                child.removeAttribute("data-skeleton-placeholder");
                if (!isTableCellOrScrollWrapper(child) && child.parentNode && childIsPlaceholder) {
                    child.parentNode.removeChild(child);
                }
            }
        }

        function stripSkeletonPlaceholderNode(el) {
            if (!el) return;
            var hadSkel = Boolean(el.classList && (el.classList.contains('skeleton-loader') || el.classList.contains('kw-skeleton-cell')));
            var isPlaceholder = isSkeletonPlaceholderNode(el, hadSkel);
            el.classList.remove("skeleton-loader");
            el.classList.remove("kw-skeleton-cell");
            el.removeAttribute("data-pending");
            el.removeAttribute("data-skeleton-placeholder");
            var isTextContainer = (el.id === 'translation-container' || el.id === 'source-container');
            if (isTextContainer) {
                stripNestedSkeletonNodes(el);
                if (isPlaceholder) {
                    el.removeAttribute("title");
                    if (!el.querySelector('span.word')) {
                        el.textContent = '';
                    }
                }
                return;
            }
            if (isTableCellOrScrollWrapper(el)) {
                stripNestedSkeletonNodes(el);
                if (!el.children.length && isPlaceholder) {
                    el.textContent = '';
                }
                var tag = el.tagName ? String(el.tagName).toUpperCase() : '';
                var cellTarget = (tag === 'TD' || tag === 'TH') ? el : (el.closest ? el.closest('td, th') : null);
                var scrollTarget = (el.classList && el.classList.contains('scrollable-cell')) ? el : (el.querySelector ? el.querySelector('.scrollable-cell') : null);
                clearEmptyCellSkeletonMeta(cellTarget, scrollTarget);
                return;
            }
            var parentTd = el.closest ? el.closest('td') : null;
            var parentScroll = (el.parentNode && el.parentNode.classList && el.parentNode.classList.contains('scrollable-cell')) ? el.parentNode : null;
            if (isPlaceholder) {
                el.removeAttribute("title");
                el.textContent = '';
                if (el.parentNode) el.parentNode.removeChild(el);
            }
            clearEmptyCellSkeletonMeta(parentTd, parentScroll);
        }
        window.stripSkeletonPlaceholderNode = stripSkeletonPlaceholderNode;

        // Progressive Skeleton Auto-Resolution Hook (SSE + Short-interval Watchdog Polling + Config-Driven Budget)
        function initWatchdog() {
            if (isServerDisabled()) return;
            window._kwWatchdogResolved = false;
            if (window._kwSkeletonPollTimer) {
                clearInterval(window._kwSkeletonPollTimer);
                window._kwSkeletonPollTimer = null;
            }
            if (window._kwWatchdogMaxTimer) {
                clearTimeout(window._kwWatchdogMaxTimer);
                window._kwWatchdogMaxTimer = null;
            }
            if (window._kwWatchdogUnsubscribe) {
                window._kwWatchdogUnsubscribe();
                window._kwWatchdogUnsubscribe = null;
            }

            var isWebMode = (window.location.protocol !== 'file:') || (document.body && document.body.getAttribute('data-web-mode') === 'true');
            var sessZidEl = document.getElementById('session-zid');
            var curZid = sessZidEl ? (sessZidEl.textContent || sessZidEl.innerText || "").trim() : "";
            if (!curZid && typeof URLSearchParams === 'function') {
                var params = new URLSearchParams(window.location.search);
                curZid = params.get('session_zid') || params.get('zid') || "";
            }
            if (!curZid && document.body && document.body.getAttribute('data-zid')) {
                curZid = document.body.getAttribute('data-zid') || '';
            }
            if (!curZid && SESSION_ZID) {
                curZid = SESSION_ZID;
            }

            var hasSkeletons = countPendingSkeletons() > 0;

            if (isWebMode && curZid && hasSkeletons) {
                var baseBudgetMs = readBootstrapTimeoutMs() || 30000;
                var BUSY_EXTENSION_MS = 15000;
                var hardCeilingMs = baseBudgetMs + 60000;
                var maxBudgetMs = baseBudgetMs;
                var totalActiveElapsedMs = 0;
                var lastVisibleTime = (!document.hidden) ? Date.now() : null;
                var pollIntervalMs = 1000;
                var isPolling = false;
                var isCleanupInFlight = false;
                var resolved = false;
                var watchdogState = {
                    baseBudgetMs: baseBudgetMs,
                    maxBudgetMs: maxBudgetMs,
                    hardCeilingMs: hardCeilingMs,
                    extensionsUsed: 0,
                    resolved: false
                };

                var getActiveElapsedMs = function() {
                    if (typeof window._kwGetActiveElapsedMs === 'function' && window._kwGetActiveElapsedMs !== getActiveElapsedMs) {
                        return window._kwGetActiveElapsedMs();
                    }
                    var elapsed = totalActiveElapsedMs;
                    if (!document.hidden && lastVisibleTime) {
                        elapsed += (Date.now() - lastVisibleTime);
                    }
                    return elapsed;
                };

                window._kwWatchdog = watchdogState;
                window._kwWatchdogMaxBudgetMs = maxBudgetMs;
                window._kwGetActiveElapsedMs = getActiveElapsedMs;
                window._kwAdvanceActiveElapsedMs = function(ms) { totalActiveElapsedMs += ms; };

                var pauseWatchdogTimer = function() {
                    if (lastVisibleTime) {
                        totalActiveElapsedMs += (Date.now() - lastVisibleTime);
                        lastVisibleTime = null;
                    }
                    if (window._kwWatchdogMaxTimer) {
                        clearTimeout(window._kwWatchdogMaxTimer);
                        window._kwWatchdogMaxTimer = null;
                    }
                };

                var resumeWatchdogTimer = function() {
                    if (resolved) return;
                    if (document.hidden) return;
                    if (!lastVisibleTime) {
                        lastVisibleTime = Date.now();
                    }
                    if (window._kwWatchdogMaxTimer) {
                        clearTimeout(window._kwWatchdogMaxTimer);
                        window._kwWatchdogMaxTimer = null;
                    }
                    var currentElapsed = getActiveElapsedMs();
                    var remaining = maxBudgetMs - currentElapsed;
                    if (remaining <= 0) {
                        var pendings = countPendingSkeletons();
                        if (pendings > 0) {
                            enterHeartbeatFallback();
                            cleanupOrphanSkeletons();
                        } else {
                            stopWatchdogTimers();
                            cleanupOrphanSkeletons();
                        }
                    } else {
                        window._kwWatchdogMaxTimer = setTimeout(function() {
                            if (!resolved) {
                                var pendings = countPendingSkeletons();
                                if (pendings > 0) {
                                    enterHeartbeatFallback();
                                    cleanupOrphanSkeletons();
                                } else {
                                    stopWatchdogTimers();
                                    cleanupOrphanSkeletons();
                                }
                            }
                        }, remaining);
                    }
                };

                var executeCleanSkeletonStrip = function() {
                    if (resolved) return;
                    if (typeof navigator !== 'undefined' && navigator.onLine === false) {
                        return;
                    }
                    resolved = true;
                    window._kwWatchdogResolved = true;
                    watchdogState.resolved = true;
                    stopWatchdogTimers();
                    var pendings = (document.querySelectorAll('.skeleton-loader, [data-pending="true"], [data-skeleton-placeholder="true"]'));
                    if (pendings.length > 0) {
                        for (var i = 0; i < pendings.length; i++) {
                            stripSkeletonPlaceholderNode(pendings[i]);
                        }
                    }
                    if (typeof window.normalizeCardSkeletons === 'function') {
                        window.normalizeCardSkeletons('timeout');
                    }
                    if (typeof window.showToast === 'function') {
                        window.showToast("Background loading timed out. Restored table editing.", "warning");
                    }
                    if (typeof fetch !== 'undefined' && curZid) {
                        readSessionStatus(curZid, {method: 'GET'})
                            .then(function(res) { if (res.ok) return res.data; })
                            .then(function(resObj) {
                                var data = (resObj && resObj.data) ? resObj.data : resObj;
                                if (data && (data.rows || data.translatedText || data.translated_text || data.sentences) && window.receiveUpdate) {
                                    window.receiveUpdate(data);
                                }
                            })
                            // Non-fatal: best-effort post-timeout status fetch may abort or be superseded.
                            .catch(function(err) { console.debug("[Watchdog] Post-timeout status probe skipped:", err); });
                    }
                };

                var enterHeartbeatFallback = function() {
                    if (resolved) return;
                    var remaining = countPendingSkeletons();
                    if (remaining === 0) return;
                    window._kwIsHeartbeat = true;
                    pollIntervalMs = 3000;
                    if (window._kwSkeletonPollTimer) {
                        clearInterval(window._kwSkeletonPollTimer);
                        window._kwSkeletonPollTimer = null;
                    }
                    window._kwSkeletonPollTimer = setInterval(pollSessionStatus, 3000);
                };
                window._kwEnterHeartbeatFallback = enterHeartbeatFallback;

                var cleanupOrphanSkeletons = function() {
                    if (resolved || isCleanupInFlight) return;
                    if (typeof navigator !== 'undefined' && navigator.onLine === false) {
                        enterHeartbeatFallback();
                        return;
                    }
                    if (isWebMode && curZid && typeof fetch !== 'undefined') {
                        isCleanupInFlight = true;
                        readSessionStatus(curZid, {method: 'GET'})
                            .then(function(res) {
                                isCleanupInFlight = false;
                                if (res.ok) return res.data;
                                throw new Error("status fetch failed");
                            })
                            .then(function(resObj) {
                                if (resolved) return;
                                var sData = (resObj && resObj.data) ? resObj.data : resObj;
                                var isBusy = sData ? (
                                    (sData.stage === 'translating' || (sData.status && sData.status.stage === 'translating') || sData.worker_status === 'running') &&
                                    sData.is_finished !== true &&
                                    (!sData.status || sData.status.is_finished !== true)
                                ) : false;
                                var currentElapsed = getActiveElapsedMs();
                                if (isBusy && currentElapsed < hardCeilingMs && maxBudgetMs < hardCeilingMs) {
                                    // Backend is actively translating (e.g. Argos ML translation in progress):
                                    // Extend watchdog budget monotonically within hardCeilingMs.
                                    maxBudgetMs = Math.min(hardCeilingMs, maxBudgetMs + BUSY_EXTENSION_MS);
                                    watchdogState.maxBudgetMs = maxBudgetMs;
                                    watchdogState.extensionsUsed += 1;
                                    window._kwWatchdogMaxBudgetMs = maxBudgetMs;
                                    window._kwIsHeartbeat = false;
                                    pollIntervalMs = 1000;
                                    resumeWatchdogTimer();
                                    startWatchdogPolling(true);
                                    return;
                                }

                                var isDone = sData ? (sData.is_finished === true || sData.stage === 'finished' || (sData.status && (sData.status.is_finished === true || sData.status === 'finished'))) : false;
                                if (isDone) {
                                    if ((sData.rows || sData.translatedText || sData.translated_text || sData.sentences) && window.receiveUpdate) {
                                        window.receiveUpdate(sData);
                                    }
                                    completeWatchdog(true);
                                    return;
                                }

                                executeCleanSkeletonStrip();
                            })
                            .catch(function(error) {
                                isCleanupInFlight = false;
                                if (error && error.name === 'StaleStatusRead') return;
                                if (typeof navigator !== 'undefined' && navigator.onLine === false) {
                                    enterHeartbeatFallback();
                                    return;
                                }
                                executeCleanSkeletonStrip();
                            });
                    } else {
                        executeCleanSkeletonStrip();
                    }
                };
                window.cleanupOrphanSkeletons = cleanupOrphanSkeletons;

                var stopPolling = function() {
                    if (window._kwSkeletonPollTimer) {
                        clearInterval(window._kwSkeletonPollTimer);
                        window._kwSkeletonPollTimer = null;
                    }
                };

                var stopWatchdogTimers = function() {
                    stopPolling();
                    if (window._kwWatchdogMaxTimer) {
                        clearTimeout(window._kwWatchdogMaxTimer);
                        window._kwWatchdogMaxTimer = null;
                    }
                    if (window._kwWatchdogUnsubscribe) {
                        window._kwWatchdogUnsubscribe();
                        window._kwWatchdogUnsubscribe = null;
                    }
                };

                var completeWatchdog = function(isDone) {
                    resolved = true;
                    window._kwWatchdogResolved = true;
                    watchdogState.resolved = true;
                    stopWatchdogTimers();
                    if (isDone && typeof window.normalizeCardSkeletons === 'function') {
                        window.normalizeCardSkeletons('finished');
                    }
                    if (window.onSessionReload) {
                        window.onSessionReload();
                    }
                };

                var pollSessionStatus = function() {
                    if (document.hidden) {
                        return;
                    }
                    if (isSavePending()) return;
                    if (streamRecovery && streamRecovery.phase === 'syncing') return;
                    if (resolved) {
                        stopPolling();
                        return;
                    }
                    if (lastManualStatusAt !== null && Date.now() - lastManualStatusAt < pollIntervalMs) return;
                    var currentElapsed = getActiveElapsedMs();
                    if (currentElapsed >= hardCeilingMs) {
                        if (typeof navigator !== 'undefined' && navigator.onLine === false) {
                            enterHeartbeatFallback();
                        } else {
                            executeCleanSkeletonStrip();
                        }
                        return;
                    }
                    if (currentElapsed >= maxBudgetMs) {
                        var remainingPendings = countPendingSkeletons();
                        if (remainingPendings > 0 && !window._kwIsHeartbeat) {
                            enterHeartbeatFallback();
                            cleanupOrphanSkeletons();
                            return;
                        } else if (remainingPendings === 0) {
                            stopPolling();
                            cleanupOrphanSkeletons();
                            return;
                        }
                    }
                    if (isPolling) return;
                    isPolling = true;

                    var fetchOpts = { method: 'GET', headers: backendHeaders({ 'Accept': 'application/json' }) };

                    readSessionStatus(curZid, fetchOpts)
                        .then(function(res) {
                            if (res.ok) return res.data;
                            throw new Error("status endpoint error");
                        })
                        .then(function(resObj) {
                            var data = (resObj && resObj.data) ? resObj.data : resObj;
                            if (data && typeof window.updateActiveProvider === 'function') {
                                var sTextP = data.active_text_provider || data.activeTextProvider;
                                var sLemmaP = data.active_lemma_provider || data.activeLemmaProvider;
                                var sGenP = data.active_provider || data.activeProvider;
                                if (data.status) {
                                    sTextP = sTextP || data.status.active_text_provider || data.status.activeTextProvider;
                                    sLemmaP = sLemmaP || data.status.active_lemma_provider || data.status.activeLemmaProvider;
                                    sGenP = sGenP || data.status.active_provider || data.status.activeProvider;
                                }
                                if (sTextP) window.updateActiveProvider('text', sTextP);
                                if (sLemmaP) window.updateActiveProvider('lemma', sLemmaP);
                                if (sGenP && !sTextP && !sLemmaP) window.updateActiveProvider(null, sGenP);
                            }
                            if (data) {
                                var isBusy = ((data.stage === 'translating' || (data.status && data.status.stage === 'translating') || data.worker_status === 'running') &&
                                    data.is_finished !== true &&
                                    (!data.status || data.status.is_finished !== true));
                                if (isBusy) {
                                    if (window._kwIsHeartbeat && getActiveElapsedMs() < hardCeilingMs && maxBudgetMs < hardCeilingMs) {
                                        window._kwIsHeartbeat = false;
                                        pollIntervalMs = 1000;
                                        startWatchdogPolling(true);
                                    }
                                }
                            }
                            if (data && (data.rows || data.translatedText || data.translated_text || data.sentences || data.is_finished || data.stage === 'finished' || (data.status && (data.status.is_finished || data.status === 'finished')))) {
                                if ((data.rows || data.translatedText || data.translated_text || data.sentences) && window.receiveUpdate) {
                                    window.receiveUpdate(data);
                                }
                                var remaining = countPendingSkeletons();
                                var isDone = (data.is_finished === true || data.stage === 'finished' || (data.status && (data.status.is_finished === true || data.status === 'finished' || data.status.stage === 'finished')));
                                if (isDone || remaining === 0) {
                                    completeWatchdog(isDone);
                                }
                            }
                        })
                        .catch(function(err) {
                            if (err.name === 'StaleStatusRead') return;
                            if (typeof navigator !== 'undefined' && navigator.onLine === false) {
                                enterHeartbeatFallback();
                                return;
                            }
                            updateSyncFeedback('failed', 'Session status unavailable: ' + err.message);
                        })
                        .finally(function() {
                            isPolling = false;
                        });
                };

                var startWatchdogPolling = /** @param {boolean=} restart */ function(restart) {
                    if (resolved) return;
                    if (typeof fetch === 'undefined') return;
                    var remaining = countPendingSkeletons();
                    if (remaining === 0) return;
                    if (restart && window._kwSkeletonPollTimer) {
                        clearInterval(window._kwSkeletonPollTimer);
                        window._kwSkeletonPollTimer = null;
                    }
                    if (!window._kwSkeletonPollTimer) {
                        window._kwSkeletonPollTimer = setInterval(pollSessionStatus, pollIntervalMs);
                        setTimeout(pollSessionStatus, 300);
                    }
                };

                if (!document.hidden) {
                    resumeWatchdogTimer();
                }

                // Visibility-aware listener: pause polling & watchdog timer when hidden, resume & probe on tab activation
                var onVisibilityChange = function() {
                    if (document.hidden) {
                        pauseWatchdogTimer();
                        stopPolling();
                    } else {
                        resumeWatchdogTimer();
                        var remaining = countPendingSkeletons();
                        if (remaining > 0 && !resolved) {
                            startWatchdogPolling();
                            if (typeof window._kwPollSessionStatus === 'function') {
                                window._kwPollSessionStatus();
                            } else {
                                pollSessionStatus();
                            }
                        }
                    }
                };
                window._kwWatchdogOnVisibility = onVisibilityChange;

                if (!window._kwVisibilityListenerAttached) {
                    window._kwVisibilityListenerAttached = true;
                    document.addEventListener('visibilitychange', function() {
                        if (typeof window._kwWatchdogOnVisibility === 'function') {
                            window._kwWatchdogOnVisibility();
                        }
                    });
                }

                // Start concurrent watchdog polling if visible
                if (!document.hidden) {
                    startWatchdogPolling();
                }

                var connectSse = /** @param {boolean=} forceReconnect */ function(forceReconnect) {
                    if (resolved || !window.SSEBridge) return;
                    try {
                        if (forceReconnect && window.SSEBridge.getActiveZid() === curZid && typeof window.SSEBridge.reconnect === 'function') {
                            window.SSEBridge.reconnect(true);
                        } else {
                            window.SSEBridge.connect(curZid, SERVER_URL, getApiToken());
                        }
                    } catch (sseErr) {
                        // Non-fatal: EventSource transport unavailable; watchdog polling fallback remains active.
                        console.debug("[SSE] Watchdog stream attach failed:", sseErr);
                    }
                };

                var onWatchdogStreamEvent = function(parsed) {
                    if (resolved || !parsed) return;
                    if (parsed.type === 'stage' || parsed.type === 'update' || parsed.rows || parsed.stage || parsed.is_finished) {
                        var remaining = countPendingSkeletons();
                        var isDone = (parsed.is_finished === true || parsed.stage === 'finished' ||
                            (parsed.status && (parsed.status.is_finished === true || parsed.status === 'finished' || parsed.status.stage === 'finished')));
                        if (isDone || remaining === 0) {
                            completeWatchdog(isDone);
                        }
                    }
                };

                window.startPolling = startWatchdogPolling;
                window._kwStartWatchdogPolling = startWatchdogPolling;
                window._kwPollSessionStatus = pollSessionStatus;
                window._kwConnectSse = connectSse;

                if (window.SSEBridge && typeof window.SSEBridge.subscribe === 'function') {
                    window._kwWatchdogUnsubscribe = window.SSEBridge.subscribe(onWatchdogStreamEvent);
                }

                // Channel: Shared persistent SSEBridge stream running concurrently with watchdog polling
                connectSse(false);

                if (!window._kwNetworkListenersAttached) {
                    window._kwNetworkListenersAttached = true;
                    window.addEventListener('online', function() {
                        var remaining = countPendingSkeletons();
                        if (remaining > 0) {
                            if (typeof window._kwStartWatchdogPolling === 'function') {
                                window._kwStartWatchdogPolling(true);
                            }
                            if (typeof window._kwPollSessionStatus === 'function') {
                                window._kwPollSessionStatus();
                            }
                        }
                    });

                    var focusDebounceTimer = null;
                    window.addEventListener('focus', function() {
                        var remaining = countPendingSkeletons();
                        if (remaining > 0) {
                            if (focusDebounceTimer) clearTimeout(focusDebounceTimer);
                            focusDebounceTimer = setTimeout(function() {
                                if (typeof window._kwStartWatchdogPolling === 'function') {
                                    window._kwStartWatchdogPolling(false);
                                }
                                if (typeof window._kwPollSessionStatus === 'function') {
                                    window._kwPollSessionStatus();
                                }
                                if (window.SSEBridge && typeof window.SSEBridge.reconnect === 'function') {
                                    window.SSEBridge.reconnect(false);
                                }
                            }, 150);
                        }
                    });
                }
            }
        }
        window.initWatchdog = initWatchdog;
        try {
            initWatchdog();
        } catch(e) { console.error("[Watchdog] initWatchdog failed:", e); }

        var workerLaunched = false;
        var wlEl = document.getElementById('worker-launched');
        if (wlEl && String(wlEl.textContent || wlEl.innerText || '').trim() === 'true') {
            workerLaunched = true;
        }

        var sourceContainer = document.getElementById('source-container');
        var spans = sourceContainer ? sourceContainer.getElementsByTagName('span') : [];
         var tokenSpans = [];
        for (var i = 0; i < spans.length; i++) {
            var sp = spans[i];
            if (sp.classList.contains('word')) {
                tokenSpans.push(sp);
                if (sp.classList.contains('flipped')) {
                    sp.classList.remove('flipped');
                    var orig = sp.getAttribute('data-original-text');
                    if (orig) sp.textContent = orig;
                }
            }
        }
        var lemmaTable = document.getElementById('lemma-table');
        if (lemmaTable) {
            var tbodies = lemmaTable.getElementsByTagName('tbody');
            var rowsContainer = tbodies.length > 0 ? tbodies[0] : lemmaTable;
            var allRows = rowsContainer.getElementsByTagName('tr');
            for (var i = 0; i < allRows.length; i++) {
                if (allRows[i].getAttribute('data-row-id') !== null) {
                    tableRows.push(allRows[i]);
                }
            }
        }

        /** @param {number|string|null|undefined} rowId */
        function findTableRowById(rowId) {
            if (rowId === undefined || rowId === null) return null;
            var rIdStr = String(rowId);
            var rows = (typeof tableRows !== 'undefined' && tableRows && tableRows.length > 0)
                ? tableRows
                :  (document.querySelectorAll('#lemma-table tbody tr[data-row-id], #lemma-table tr[data-row-id]'));
            for (var k = 0; k < rows.length; k++) {
                var tr = rows[k];
                if (getRowGroupIds(tr).indexOf(rIdStr) !== -1) {
                    return tr;
                }
            }
            return null;
        }

        /** @param {HTMLElement|null|undefined} tr */
        function getRowLemma(tr) {
            if (!tr) return '';
            var lemCell = findSemanticCell(tr, 'col-lemma', getConfiguredLemmaColName(), ['WordSource', 'lemma']);
            if (!lemCell) return '';
            var txt = (lemCell.textContent || lemCell.innerText || '').trim();
            return txt.toLowerCase();
        }

        /** @param {number|string|null|undefined} rowId */
        function getLemmaByRowId(rowId) {
            if (rowId === undefined || rowId === null) return '';
            var strId = String(rowId);
            var tr = findTableRowById(strId);
            if (tr) {
                var l = getRowLemma(tr);
                if (l) return l;
            }
            if (window.WorkspaceTabs && typeof window.WorkspaceTabs.getCards === 'function') {
                var allC = window.WorkspaceTabs.getCards();
                if (allC && allC.length > 0) {
                    for (var c = 0; c < allC.length; c++) {
                        var words = allC[c].words;
                        if (words) {
                            for (var w = 0; w < words.length; w++) {
                                var wObj = words[w];
                                if (String(wObj.row_id) === strId) return (wObj.lemma || '').trim().toLowerCase();
                                if (wObj.all_row_ids) {
                                    for (var a = 0; a < wObj.all_row_ids.length; a++) {
                                        if (String(wObj.all_row_ids[a]) === strId) return (wObj.lemma || '').trim().toLowerCase();
                                    }
                                }
                            }
                        }
                    }
                }
            }
            return '';
        }

        function occurrenceCoordKey(sentenceIdx, tokenOrder) {
            if (sentenceIdx === undefined || sentenceIdx === null || tokenOrder === undefined || tokenOrder === null) return '';
            var sStr = String(sentenceIdx).trim();
            var tStr = String(tokenOrder).trim();
            if (!/^[0-9]+$/.test(sStr) || !/^[0-9]+$/.test(tStr)) return '';
            return Number(sStr) + ':' + Number(tStr);
        }

        function getActiveCardSentenceIdx() {
            if (window.WorkspaceTabs && typeof window.WorkspaceTabs.getActiveCard === 'function') {
                var activeCard = window.WorkspaceTabs.getActiveCard();
                if (activeCard && activeCard.sentence_idx !== undefined && activeCard.sentence_idx !== null) {
                    return Number(activeCard.sentence_idx);
                }
            }
            if (window.AppState && window.AppState.activeSentenceIdx !== undefined && window.AppState.activeSentenceIdx !== null) {
                return Number(window.AppState.activeSentenceIdx);
            }
            return null;
        }
        window.getActiveCardSentenceIdx = getActiveCardSentenceIdx;

        function resolveTokenSentenceIdx(item, tokByVidx) {
            if (item && item.sentence_idx !== undefined && item.sentence_idx !== null && !isNaN(Number(item.sentence_idx))) {
                return Number(item.sentence_idx);
            }
            var tok = (tokByVidx && item) ? tokByVidx[String(item.visual_idx)] : null;
            if (!tok && item && typeof findTokenDataByVisualIdx === 'function') {
                tok = findTokenDataByVisualIdx(item.visual_idx);
            }
            if (tok && tok.sentence_idx !== undefined && tok.sentence_idx !== null && !isNaN(Number(tok.sentence_idx))) {
                return Number(tok.sentence_idx);
            }
            return null;
        }

        function isTokenForActiveCard(item, activeSentIdx, tokByVidx) {
            if (!item) return false;
            if (activeSentIdx === null || activeSentIdx === undefined || isNaN(Number(activeSentIdx))) return true;
            var activeNum = Number(activeSentIdx);
            if (item.card_sentence_idx !== undefined && item.card_sentence_idx !== null && !isNaN(Number(item.card_sentence_idx))) {
                return Number(item.card_sentence_idx) === activeNum;
            }
            if (activeNum === 0) return false;
            return resolveTokenSentenceIdx(item, tokByVidx) === activeNum;
        }

        function getVisibleActiveTokenSelections(tokByVidx) {
            var list = (window.AppState && Array.isArray(window.AppState.activeTokenSelections)) ? window.AppState.activeTokenSelections : [];
            var activeSentIdx = getActiveCardSentenceIdx();
            if (activeSentIdx === null || activeSentIdx === undefined) return list.slice();
            return list.filter(function(item) { return isTokenForActiveCard(item, activeSentIdx, tokByVidx); });
        }

        function getWordOccurrenceKeys(word, card) {
            var keys = [];
            if (!word) return keys;
            if (Array.isArray(word.occurrence_targets) && word.occurrence_targets.length > 0) {
                for (var i = 0; i < word.occurrence_targets.length; i++) {
                    var t = word.occurrence_targets[i];
                    var k = occurrenceCoordKey(t && t.sentence_idx, t && t.token_order);
                    if (k && keys.indexOf(k) === -1) keys.push(k);
                }
                if (keys.length > 0) return keys;
            }
            var sVal = (word.sentence_idx !== undefined && word.sentence_idx !== null && String(word.sentence_idx) !== '')
                ? Number(word.sentence_idx)
                : (card && card.sentence_idx !== undefined ? Number(card.sentence_idx) : 1);
            if (!(sVal > 0)) sVal = 1;
            var tVal = (word.token_order !== undefined && word.token_order !== null && String(word.token_order) !== '')
                ? word.token_order
                : word.row_id;
            var single = occurrenceCoordKey(sVal, tVal);
            if (single) keys.push(single);
            return keys;
        }

        function getDomRowOccurrenceKeys(row) {
            var keys = [];
            if (!row) return keys;
            var targetsAttr = row.getAttribute('data-occurrence-targets');
            if (targetsAttr) {
                try {
                    var parsed = JSON.parse(targetsAttr);
                    if (Array.isArray(parsed) && parsed.length > 0) {
                        for (var i = 0; i < parsed.length; i++) {
                            var t = parsed[i];
                            var k = occurrenceCoordKey(t && t.sentence_idx, t && t.token_order);
                            if (k && keys.indexOf(k) === -1) keys.push(k);
                        }
                        if (keys.length > 0) return keys;
                    }
                } catch (e) { console.error('[Kardenwort] Malformed data-occurrence-targets JSON:', e); }
            }
            var sAttr = row.getAttribute('data-sentence-idx');
            var tAttr = row.getAttribute('data-token-order');
            var sNum = (sAttr !== null && sAttr !== '' && Number(sAttr) > 0) ? Number(sAttr) : 1;
            var tVal = (tAttr !== null && tAttr !== '') ? tAttr : row.getAttribute('data-row-id');
            var fallback = occurrenceCoordKey(sNum, tVal);
            if (fallback) keys.push(fallback);
            return keys;
        }

        function countCardWordCoords(words, card) {
            var counts = {};
            (words || []).forEach(function(word) {
                getWordOccurrenceKeys(word, card).forEach(function(k) {
                    counts[k] = (counts[k] || 0) + 1;
                });
            });
            return counts;
        }

        function countDomRowCoords(rows) {
            var counts = {};
            for (var i = 0; i < rows.length; i++) {
                getDomRowOccurrenceKeys(rows[i]).forEach(function(k) {
                    counts[k] = (counts[k] || 0) + 1;
                });
            }
            return counts;
        }

        function syncSelectionsToCardsAndState() {
            if (!window.AppState) window.AppState = {rows: {}, selectedOccurrences: {}, overviewSelections: {}, activeTokenSelections: []};
            var nextOccurrences = {};
            var nextOverview = {};
            var cards = window.WorkspaceTabs ? window.WorkspaceTabs.getCards() : [];
            if (cards && cards.length > 0) {
                var activeCard = (typeof window.WorkspaceTabs.getActiveCard === 'function') ? window.WorkspaceTabs.getActiveCard() : null;
                if (activeCard) {
                    var activeIds = [];
                    for (var sk in selectedRowIdsMap) {
                        if (selectedRowIdsMap.hasOwnProperty(sk)) activeIds.push(sk);
                    }
                    activeCard.selected_ids = activeIds;
                }
                cards.forEach(function(card) {
                    var isOvCard = Number(card.sentence_idx) === 0;
                    var cardSelMap = {};
                    (card.selected_ids || []).forEach(function(id) { cardSelMap[String(id)] = true; });
                    var coordCounts = isOvCard ? {} : countCardWordCoords(card.words, card);
                    (card.words || []).forEach(function(word) {
                        var isWordSel = cardSelMap.hasOwnProperty(String(word.row_id)) ||
                            (Array.isArray(word.all_row_ids) && word.all_row_ids.some(function(aid) { return cardSelMap.hasOwnProperty(String(aid)); }));
                        if (!isWordSel) return;
                        var wLemNorm = String(word.lemma || '').trim().toLowerCase();
                        getWordOccurrenceKeys(word, card).forEach(function(k) {
                            if (isOvCard) {
                                nextOverview[k] = true;
                            } else {
                                var outKey = (coordCounts[k] > 1 && wLemNorm) ? (k + ':' + wLemNorm) : k;
                                nextOccurrences[outKey] = true;
                            }
                        });
                    });
                });
            } else {
                var rows = (typeof tableRows !== 'undefined' && tableRows && tableRows.length > 0)
                    ? tableRows
                    : document.querySelectorAll('#lemma-table tbody tr[data-row-id], #lemma-table tr[data-row-id]');
                var domCoordCounts = countDomRowCoords(rows);
                for (var i = 0; i < rows.length; i++) {
                    var r = rows[i];
                    var pIds = getRowGroupIds(r);
                    var isRowSel = pIds.some(function(id) { return selectedRowIdsMap.hasOwnProperty(id); });
                    if (!isRowSel) continue;
                    var rowLemNorm = String(readRowTargetLemma(r) || '').trim().toLowerCase();
                    getDomRowOccurrenceKeys(r).forEach(function(k) {
                        var outKey = (domCoordCounts[k] > 1 && rowLemNorm) ? (k + ':' + rowLemNorm) : k;
                        nextOccurrences[outKey] = true;
                    });
                }
            }
            window.AppState.selectedOccurrences = nextOccurrences;
            window.AppState.overviewSelections = nextOverview;
        }

        function selectionOverlay() {
            var pending = JSON.parse(window.getDeltas());
            if (saveState && saveState.phase === 'saving') pending = pending.concat(saveState.snapshot);
            if (nativeSaveSnapshot) pending = pending.concat(nativeSaveSnapshot.deltas);
            var overlay = { occurrences: {}, overview_selections: {} };
            for (var i = 0; i < pending.length; i++) {
                var delta = pending[i];
                if (!delta || delta.column !== 'DeskSelected') continue;
                var isOv = Boolean(delta.overview) || Number(delta.sentence_idx) === 0;
                var sTarget = (isOv && delta.target_sentence_idx !== undefined && delta.target_sentence_idx !== null)
                    ? delta.target_sentence_idx
                    : delta.sentence_idx;
                var key = occurrenceCoordKey(sTarget, delta.token_order);
                if (!key) continue;
                var targetMap = isOv ? overlay.overview_selections : overlay.occurrences;
                var stateMap = isOv
                    ? ((window.AppState && window.AppState.overviewSelections) || {})
                    : ((window.AppState && window.AppState.selectedOccurrences) || {});
                var dLem = delta.target_lemma ? String(delta.target_lemma).trim().toLowerCase() : '';
                var qualifiedKey = dLem ? (key + ':' + dLem) : '';
                var effectiveKey = (qualifiedKey && Object.prototype.hasOwnProperty.call(stateMap, qualifiedKey)) ? qualifiedKey : key;
                targetMap[effectiveKey] = Boolean(stateMap[effectiveKey]);
            }
            return overlay;
        }

        function isActiveTokenSelectedByMembership(item, membershipProjection) {
            if (isDerivedOrphanTokenItem(item)) return true;
            var sIdx = resolveTokenSentenceIdx(item);
            var tOrd = item && item.token_order;
            var key = occurrenceCoordKey(sIdx, tOrd);
            if (!key) return true;
            var isOvToken = item && item.card_sentence_idx !== undefined && item.card_sentence_idx !== null && Number(item.card_sentence_idx) === 0;
            var map = isOvToken
                ? (membershipProjection && membershipProjection.overview_selections)
                : (membershipProjection && membershipProjection.occurrences);
            return isCoordSelectedInMap(map, key);
        }

        function matchesTagEventRow(row, data) {
            var hasSent = data.sentence_idx !== undefined && data.sentence_idx !== null && String(data.sentence_idx) !== '';
            var hasTok = data.token_order !== undefined && data.token_order !== null && String(data.token_order) !== '';
            var rowSent = row.getAttribute('data-sentence-idx');
            var eventIsOv = Boolean(data.overview) || (hasSent && Number(data.sentence_idx) === 0);
            var rowIsOv = (rowSent !== null && rowSent !== '' && Number(rowSent) === 0);
            if (eventIsOv !== rowIsOv) return false;
            if (eventIsOv) {
                var targetSent = (data.target_sentence_idx !== undefined && data.target_sentence_idx !== null)
                    ? String(data.target_sentence_idx) : '';
                var keys = getDomRowOccurrenceKeys(row);
                if (hasTok && targetSent) {
                    return keys.indexOf(Number(targetSent) + ':' + Number(data.token_order)) !== -1;
                }
                if (hasTok) {
                    return row.getAttribute('data-token-order') === String(data.token_order) ||
                        keys.some(function(k) { return k.split(':')[1] === String(Number(data.token_order)); });
                }
                var ovRowId = data.row_id !== undefined && data.row_id !== null ? String(data.row_id) : '';
                return Boolean(ovRowId) && (String(row.getAttribute('data-row-id')) === ovRowId || getRowGroupIds(row).indexOf(ovRowId) !== -1);
            }
            if (hasTok && hasSent) {
                return row.getAttribute('data-token-order') === String(data.token_order) && rowSent === String(data.sentence_idx);
            }
            var targetRowId = data.row_id !== undefined && data.row_id !== null ? String(data.row_id) : '';
            if (!targetRowId) return false;
            var groupIds = getRowGroupIds(row);
            var idMatch = String(row.getAttribute('data-row-id')) === targetRowId || groupIds.indexOf(targetRowId) !== -1;
            return idMatch && (!hasSent || !rowSent || rowSent === String(data.sentence_idx));
        }

        function matchesTagEventWord(word, card, data) {
            var hasSent = data.sentence_idx !== undefined && data.sentence_idx !== null && String(data.sentence_idx) !== '';
            var hasTok = data.token_order !== undefined && data.token_order !== null && String(data.token_order) !== '';
            var eventIsOv = Boolean(data.overview) || (hasSent && Number(data.sentence_idx) === 0);
            var cardIsOv = Number(card && card.sentence_idx) === 0;
            if (eventIsOv !== cardIsOv) return false;
            if (eventIsOv) {
                var keys = getWordOccurrenceKeys(word, card);
                var targetSent = (data.target_sentence_idx !== undefined && data.target_sentence_idx !== null)
                    ? String(data.target_sentence_idx) : '';
                if (hasTok && targetSent) {
                    return keys.indexOf(Number(targetSent) + ':' + Number(data.token_order)) !== -1;
                }
                if (hasTok) {
                    return String(word.token_order) === String(data.token_order) ||
                        keys.some(function(k) { return k.split(':')[1] === String(Number(data.token_order)); });
                }
                var ovRowId = data.row_id !== undefined && data.row_id !== null ? String(data.row_id) : '';
                var ovAllIds = (word.all_row_ids || []).map(String);
                return Boolean(ovRowId) && (String(word.row_id) === ovRowId || ovAllIds.indexOf(ovRowId) !== -1);
            }
            var wordSent = word.sentence_idx !== undefined ? word.sentence_idx : card.sentence_idx;
            if (hasTok && hasSent) {
                return String(word.token_order) === String(data.token_order) && String(wordSent) === String(data.sentence_idx);
            }
            var targetRowId = data.row_id !== undefined && data.row_id !== null ? String(data.row_id) : '';
            if (!targetRowId) return false;
            var allIds = (word.all_row_ids || []).map(String);
            return String(word.row_id) === targetRowId || allIds.indexOf(targetRowId) !== -1;
        }

        function pruneSelectionFocusByMembership(membershipProjection) {
            var activePruned = false;
            var activeList = window.AppState && window.AppState.activeTokenSelections;
            if (Array.isArray(activeList) && activeList.length > 0) {
                var beforeActive = activeList.length;
                window.AppState.activeTokenSelections = activeList.filter(function(item) {
                    return isActiveTokenSelectedByMembership(item, membershipProjection);
                });
                if (window.AppState.activeTokenSelections.length !== beforeActive) {
                    activePruned = true;
                    rebuildOrphanWordIdxsMap();
                }
            }
            var bookmarksPruned = (typeof window.pruneMvpBookmarksByMembership === 'function')
                ? window.pruneMvpBookmarksByMembership(membershipProjection)
                : false;
            return { activePruned: activePruned, bookmarksPruned: bookmarksPruned };
        }

        function resetFocusWhenSelectionEmpty(hasAnyMembership) {
            var activeLen = getVisibleActiveTokenSelections().length;
            if (!hasAnyMembership && activeLen === 0) {
                hasInteractiveFocus = false;
                lastClickedRowId = null;
                focusedRowId = null;
            }
        }

        function applyTagToRowGroup(row, isSelected) {
            var groupIds = getRowGroupIds(row);
            for (var g = 0; g < groupIds.length; g++) {
                if (isSelected) selectedRowIdsMap[groupIds[g]] = true;
                else delete selectedRowIdsMap[groupIds[g]];
                initialHighlights[groupIds[g]] = isSelected;
            }
            var cb = row.querySelector('.kw-tag-checkbox');
            if (cb && cb.checked !== isSelected) cb.checked = isSelected;
        }

        function applyTagEventToDomRows(rows, data, isSelected) {
            var matchedCount = 0;
            for (var i = 0; i < rows.length; i++) {
                var row = rows[i];
                if (!matchesTagEventRow(row, data)) continue;
                applyTagToRowGroup(row, isSelected);
                matchedCount++;
            }
            return matchedCount;
        }

        function applyTagEventToCards(data, isSelected) {
            var cards = window.WorkspaceTabs ? window.WorkspaceTabs.getCards() : [];
            var selVal = isSelected ? '1' : '0';
            cards.forEach(function(card) {
                var nextSelected = [];
                var cardSelSet = {};
                (card.selected_ids || []).forEach(function(id) { cardSelSet[String(id)] = true; });
                (card.words || []).forEach(function(word) {
                    var rStr = String(word.row_id);
                    if (matchesTagEventWord(word, card, data)) {
                        word.selected = selVal;
                        if (isSelected) cardSelSet[rStr] = true;
                        else delete cardSelSet[rStr];
                    }
                    if (cardSelSet[rStr]) nextSelected.push(rStr);
                });
                card.selected_ids = nextSelected;
            });
        }

        function resolveTagEventRows() {
            if (typeof tableRows !== 'undefined' && tableRows && tableRows.length > 0) return tableRows;
            return document.querySelectorAll('#lemma-table tbody tr[data-row-id], #lemma-table tr[data-row-id]');
        }

        function applyTagUpdatedEvent(data) {
            if (!data) return;
            window.AppState = window.AppState || {rows: {}, selectedOccurrences: {}, overviewSelections: {}, activeTokenSelections: []};
            window.AppState.selectedOccurrences = window.AppState.selectedOccurrences || {};
            window.AppState.overviewSelections = window.AppState.overviewSelections || {};
            var isSelected = Boolean(data.status);
            var matchedDom = applyTagEventToDomRows(resolveTagEventRows(), data, isSelected);
            applyTagEventToCards(data, isSelected);
            syncSelectionsToCardsAndState();
            if (isSelected) {
                if (matchedDom > 0) hasInteractiveFocus = true;
            } else {
                var activeCardHasSelection = Object.keys(selectedRowIdsMap).length > 0;
                pruneSelectionFocusByMembership({
                    occurrences: window.AppState.selectedOccurrences,
                    overview_selections: window.AppState.overviewSelections
                });
                resetFocusWhenSelectionEmpty(activeCardHasSelection);
            }
            updateRowStyles();
            updateBidirectionalHighlights();
            if (typeof refreshBookmarkClasses === 'function') refreshBookmarkClasses();
            updateToolbarState();
        }
        window.applyTagUpdatedEvent = applyTagUpdatedEvent;

        function hasMapChanged(currentMap, nextMap) {
            var cur = currentMap || {};
            var nxt = nextMap || {};
            var removed = Object.keys(cur).some(function(k) { return cur[k] && !nxt[k]; });
            return removed || Object.keys(nxt).some(function(k) { return nxt[k] && !cur[k]; });
        }

        function hasSelectionChanged(state, nextProjection) {
            return hasMapChanged(state.selectedOccurrences, nextProjection.occurrences) ||
                hasMapChanged(state.overviewSelections, nextProjection.overview_selections);
        }

        function shouldProjectSharedSelection(changed, pruned) {
            return changed || pruned.activePruned || pruned.bookmarksPruned;
        }

        function updateFocusAfterSharedSelection(isInitialSync, activeChanged, activeCardHasSelection, focusPruned) {
            if (!isInitialSync && activeChanged && activeCardHasSelection) {
                hasInteractiveFocus = true;
                return;
            }
            if (activeChanged || focusPruned) {
                resetFocusWhenSelectionEmpty(activeCardHasSelection);
            }
        }

        function usesFlatTsvSelectionPlane() {
            return Boolean(window.__CONFIG__ && window.__CONFIG__.storage_backend === 'tsv');
        }

        function projectFlatTsvOverviewSelections(occurrences) {
            var overview = {};
            Object.keys(occurrences || {}).forEach(function(k) {
                if (occurrences[k]) overview[k] = true;
            });
            return overview;
        }

        function countSharedCoordBuckets(rawMap) {
            var counts = {};
            Object.keys(rawMap || {}).forEach(function(k) {
                var entry = rawMap[k];
                if (entry && typeof entry === 'object' && entry.sentence_index !== undefined && entry.token_order !== undefined) {
                    var base = occurrenceCoordKey(entry.sentence_index, entry.token_order);
                    if (base) counts[base] = (counts[base] || 0) + 1;
                }
            });
            return counts;
        }

        function extractSharedLemmaQualifier(rawKey, entry, isSharedCoord) {
            if (entry && typeof entry === 'object' && entry.target_lemma) {
                return String(entry.target_lemma).trim().toLowerCase();
            }
            var m = String(rawKey || '').match(/^\d+:\d+:(.+)$/);
            if (m && m[1]) return m[1].trim().toLowerCase();
            if (isSharedCoord && entry && typeof entry === 'object' && entry.lemma) {
                return String(entry.lemma).trim().toLowerCase();
            }
            return '';
        }

        function resolveSharedMembershipKey(rawKey, entry, coordCounts) {
            var base = (entry && typeof entry === 'object' && entry.sentence_index !== undefined && entry.token_order !== undefined)
                ? occurrenceCoordKey(entry.sentence_index, entry.token_order)
                : '';
            var isShared = Boolean(base && coordCounts && coordCounts[base] > 1);
            var lem = extractSharedLemmaQualifier(rawKey, entry, isShared);
            if (base && lem) return base + ':' + lem;
            if (base) return base;
            return String(rawKey);
        }

        function normalizeSharedMembership(membership) {
            var out = { occurrences: {}, overview_selections: {} };
            if (!membership || typeof membership !== 'object') return out;
            var rawOcc = membership.occurrences || {};
            var occCounts = countSharedCoordBuckets(rawOcc);
            Object.keys(rawOcc).forEach(function(k) {
                var entry = rawOcc[k];
                var key = resolveSharedMembershipKey(k, entry, occCounts);
                if (key) out.occurrences[key] = Boolean(entry && typeof entry === 'object' ? entry.selected : entry);
            });
            var rawOv = membership.overview_selections || {};
            var ovCounts = countSharedCoordBuckets(rawOv);
            Object.keys(rawOv).forEach(function(k) {
                var entry = rawOv[k];
                var key = resolveSharedMembershipKey(k, entry, ovCounts);
                var isSel = (entry && typeof entry === 'object') ? (entry.selected === undefined ? true : Boolean(entry.selected)) : Boolean(entry);
                if (key && isSel) out.overview_selections[key] = true;
            });
            if (usesFlatTsvSelectionPlane() && Object.keys(out.overview_selections).length === 0) {
                out.overview_selections = projectFlatTsvOverviewSelections(out.occurrences);
            }
            return out;
        }
        window.normalizeSharedMembership = normalizeSharedMembership;

        function hasOverlayForKeys(overlayMap, keys, lemmaNorm) {
            var hasOwn = Object.prototype.hasOwnProperty;
            return keys.some(function(k) {
                var q = lemmaNorm ? (k + ':' + lemmaNorm) : '';
                return (q && hasOwn.call(overlayMap, q)) || hasOwn.call(overlayMap, k);
            });
        }

        function isSelectedInMembershipMap(map, keys, lemmaNorm) {
            var hasOwn = Object.prototype.hasOwnProperty;
            return keys.some(function(k) {
                var q = lemmaNorm ? (k + ':' + lemmaNorm) : '';
                if (q && hasOwn.call(map, q)) return Boolean(map[q]);
                return Boolean(map[k]);
            });
        }

        function mergeOverlaySection(committedMap, overlayMap) {
            var merged = {};
            Object.keys(committedMap || {}).forEach(function(k) {
                if (committedMap[k]) merged[k] = true;
            });
            Object.keys(overlayMap || {}).forEach(function(k) {
                if (overlayMap[k]) merged[k] = true;
                else delete merged[k];
            });
            return merged;
        }

        function buildMembershipProjection(normalized, overlay) {
            return {
                occurrences: mergeOverlaySection(normalized.occurrences, overlay.occurrences),
                overview_selections: mergeOverlaySection(normalized.overview_selections, overlay.overview_selections)
            };
        }

        function syncMembershipToCardsAndRows(normalized, overlay, projection) {
            var cards = window.WorkspaceTabs ? window.WorkspaceTabs.getCards() : [];
            var activeCard = (window.WorkspaceTabs && typeof window.WorkspaceTabs.getActiveCard === 'function')
                ? window.WorkspaceTabs.getActiveCard()
                : null;
            if (cards && cards.length > 0) {
                cards.forEach(function(card) {
                    var isOvCard = Number(card.sentence_idx) === 0;
                    var committedMap = isOvCard ? normalized.overview_selections : normalized.occurrences;
                    var overlayMap = isOvCard ? overlay.overview_selections : overlay.occurrences;
                    var projMap = isOvCard ? projection.overview_selections : projection.occurrences;
                    var nextSelectedIds = [];
                    var isActive = activeCard && card.seq_num === activeCard.seq_num;
                    if (isActive) selectedRowIdsMap = {};
                    (card.words || []).forEach(function(word) {
                        var keys = getWordOccurrenceKeys(word, card);
                        var lemmaNorm = String(word.lemma || '').trim().toLowerCase();
                        var hasOverlay = hasOverlayForKeys(overlayMap, keys, lemmaNorm);
                        var committedSel = isSelectedInMembershipMap(committedMap, keys, lemmaNorm);
                        if (!hasOverlay) {
                            word.selected = committedSel ? '1' : '0';
                            if (isActive) {
                                initialHighlights[String(word.row_id)] = committedSel;
                                (word.all_row_ids || []).forEach(function(aid) { initialHighlights[String(aid)] = committedSel; });
                            }
                        }
                        var projSel = isSelectedInMembershipMap(projMap, keys, lemmaNorm);
                        if (projSel) {
                            nextSelectedIds.push(String(word.row_id));
                            if (isActive) {
                                selectedRowIdsMap[String(word.row_id)] = true;
                                (word.all_row_ids || []).forEach(function(aid) { selectedRowIdsMap[String(aid)] = true; });
                            }
                        }
                    });
                    card.selected_ids = nextSelectedIds;
                });
            } else {
                selectedRowIdsMap = {};
                tableRows.forEach(function(row) {
                    var keys = getDomRowOccurrenceKeys(row);
                    var rowLemNorm = String(readRowTargetLemma(row) || '').trim().toLowerCase();
                    var hasOverlay = hasOverlayForKeys(overlay.occurrences, keys, rowLemNorm);
                    var groupIds = getRowGroupIds(row);
                    if (!hasOverlay) {
                        var committedSel = isSelectedInMembershipMap(normalized.occurrences, keys, rowLemNorm);
                        groupIds.forEach(function(id) { initialHighlights[id] = committedSel; });
                    }
                    var projSel = isSelectedInMembershipMap(projection.occurrences, keys, rowLemNorm);
                    if (projSel) {
                        groupIds.forEach(function(id) { selectedRowIdsMap[id] = true; });
                    }
                });
            }
        }

        window.applySharedSelection = function(membership, options) {
            if (!membership) return;
            var isInitialSync = Boolean(options && options.fromInitialSync);
            membershipRevision++;
            var prevActiveRows = Object.assign({}, selectedRowIdsMap);
            var overlay = selectionOverlay();
            var normalized = normalizeSharedMembership(membership);
            var state = window.AppStore.getState();
            var membershipProjection = buildMembershipProjection(normalized, overlay);
            var changed = hasSelectionChanged(state, membershipProjection);
            state.selectedOccurrences = membershipProjection.occurrences;
            state.overviewSelections = membershipProjection.overview_selections;
            var pruned = pruneSelectionFocusByMembership(membershipProjection);
            syncMembershipToCardsAndRows(normalized, overlay, membershipProjection);
            syncSelectionsToCardsAndState();
            var activeChanged = hasMapChanged(prevActiveRows, selectedRowIdsMap);
            var activeCardHasSelection = Object.keys(selectedRowIdsMap).length > 0;
            updateFocusAfterSharedSelection(isInitialSync, activeChanged, activeCardHasSelection, pruned.activePruned);
            if (!shouldProjectSharedSelection(changed, pruned)) { updateToolbarState(); return; }
            updateRowStyles();
            updateBidirectionalHighlights();
            if (typeof refreshBookmarkClasses === 'function') refreshBookmarkClasses();
            updateToolbarState();
        };

        if (window.stopSelectionBridge) window.stopSelectionBridge();
        var selectionBridge = {phase: 'stopped', timer: null};
        function stopSelectionBridge() {
            if (selectionBridge.phase === 'stopped') return true;
            var subscription = selectionBridge;
            selectionBridge = {phase: 'stopped', timer: null};
            clearInterval(subscription.timer);
            var body = JSON.stringify({session_zid: subscription.session, client_id: subscription.consumer, close: true});
            try {
                selectionReadResult(JSON.parse(window.ahkCall('get_shared_selection', body)));
                return true;
            } catch (err) {
                console.error('[Selection] Native subscription disposal failed', err);
                return false;
            }
        }
        function pollSelectionBridge(subscription) {
            if (selectionBridge !== subscription) return;
            if (!isCurrentSaveSession(subscription)) {
                stopSelectionBridge();
                return;
            }
            try {
                var response = JSON.parse(window.ahkCall('get_shared_selection', JSON.stringify({session_zid: subscription.session,
                    client_id: subscription.consumer, accept_updates: !window.isDirty(),
                    recover: subscription.phase === 'recovering' && !window.isDirty()})));
                if (selectionBridge !== subscription) return;
                var membership = selectionReadResult(response);
                response = response.data || response;
                applyNativePollResponse(subscription, response, membership);
            } catch (err) {
                if (subscription.phase === 'recovering') updateSyncFeedback('failed', err.message);
                console.error('[Selection] Native synchronization failed', err);
            }
        }
        function applyNativePollResponse(subscription, response, membership) {
            (response.events || []).forEach(function(event) {
                if (event.type === 'resync_required') {
                    subscription.phase = 'recovering';
                    updateSyncFeedback('syncing', 'Recovering committed native state...');
                } else {
                    window.noteStreamMutation();
                    window.receiveUpdate(event);
                }
            });
            if (response.snapshot) {
                statusRead = null;
                window.receiveUpdate(response.snapshot);
                subscription.phase = 'running';
                updateSyncFeedback('synced', 'Committed native state synchronized');
            }
            window.applySharedSelection(membership);
        }
        window.stopSelectionBridge = stopSelectionBridge;
        function validateNativeSubscription(consumer, interval) {
            if (typeof consumer !== 'string' || !consumer.trim()) throw new Error('Native consumer identity is required');
            if (typeof interval !== 'number' || !isFinite(interval) || interval <= 0) throw new Error('Invalid native polling interval');
        }
        window.startSelectionBridge = function(consumer, interval) {
            if (interval === undefined) interval = 200;
            validateNativeSubscription(consumer, interval);
            if (selectionBridge.consumer === consumer && selectionBridge.session === getSessionZid()) return;
            stopSelectionBridge();
            var subscription = {phase: 'running', consumer: consumer, session: getSessionZid(), timer: null};
            selectionBridge = subscription;
            subscription.timer = setInterval(function() { pollSelectionBridge(subscription); }, interval);
            pollSelectionBridge(subscription);
        };
        addEvent(window, 'pagehide', stopSelectionBridge);
        addEvent(window, 'beforeunload', stopSelectionBridge);

        window.getRowLemma = getRowLemma;
        window.getLemmaByRowId = getLemmaByRowId;
        window.syncSelectionsToCardsAndState = syncSelectionsToCardsAndState;

        var COMPOUND_JOINER_SET = new Set((window.__CONFIG__ || {}).compound_joiners || "-_.:#@");

        /** @param {string} txt */
        function isJoinerText(txt) {
            if (!txt || txt.length === 0) return false;
            for (var i = 0; i < txt.length; i++) {
                if (!COMPOUND_JOINER_SET.has(txt[i])) return false;
            }
            return true;
        }

        /** @param {Node|null} node */
        function isCompoundDelimiterNode(node) {
            if (!node) return false;
            if (node.nodeType === 3) { // Text node
                var txt = node._origVal !== undefined ? node._origVal : (node.nodeValue || node.textContent || "");
                return isJoinerText(txt);
            }
            if (node.nodeType === 1) { // Element node (e.g. <span class="sentence-delimiter">-</span>)
                if ( (node).classList &&  (node).classList.contains('sentence-delimiter')) {
                    var txt = node._origVal !== undefined ? node._origVal : (node.textContent || "");
                    return isJoinerText(txt);
                }
            }
            return false;
        }

        /** @param {HTMLElement} span */
        function findCompoundSiblingSpans(span) {
            if (!span || !span.classList || !span.classList.contains('word')) return span ? [span] : [];

            var compoundId = span.getAttribute('data-compound-id');
            var startSpan = span;
            var curr = span;
            while (curr) {
                var prevNode = (curr.previousSibling);
                if (isCompoundDelimiterNode(prevNode)) {
                    var prevSpan = ((prevNode && prevNode.previousSibling));
                    if (prevSpan && prevSpan.nodeType === 1 && prevSpan.classList && prevSpan.classList.contains('word')) {
                        startSpan = prevSpan;
                        curr = prevSpan;
                        continue;
                    }
                } else if (prevNode && prevNode.nodeType === 1 && prevNode.classList && prevNode.classList.contains('word')) {
                    var prevCompoundId = prevNode.getAttribute('data-compound-id');
                    if (compoundId && prevCompoundId && compoundId === prevCompoundId) {
                        startSpan = prevNode;
                        curr = prevNode;
                        continue;
                    }
                }
                break;
            }

            var group = [startSpan];
            curr = startSpan;
            while (curr) {
                var nextNode = (curr.nextSibling);
                if (isCompoundDelimiterNode(nextNode)) {
                    var nextSpan = ((nextNode && nextNode.nextSibling));
                    if (nextSpan && nextSpan.nodeType === 1 && nextSpan.classList && nextSpan.classList.contains('word')) {
                        group.push(nextSpan);
                        curr = nextSpan;
                        continue;
                    }
                } else if (nextNode && nextNode.nodeType === 1 && nextNode.classList && nextNode.classList.contains('word')) {
                    var nextCompoundId = nextNode.getAttribute('data-compound-id');
                    var currCompoundId = curr.getAttribute('data-compound-id');
                    if (currCompoundId && nextCompoundId && currCompoundId === nextCompoundId) {
                        group.push(nextNode);
                        curr = nextNode;
                        continue;
                    }
                }
                break;
            }

            return group;
        }
        window.isCompoundDelimiterNode = isCompoundDelimiterNode;
        window.findCompoundSiblingSpans = findCompoundSiblingSpans;

        /** @param {string} pos */
        function isNonVerbalPartOfSpeech(pos) {
            if (!pos) return false;
            var p = String(pos).trim().toLowerCase();
            if (p === 'art.' || p === 'art' || p === 'artikel' || p === 'article' ||
                p === 'pron.' || p === 'pron' || p === 'pronoun' || p === 'pronomen' ||
                p === 'det.' || p === 'det' || p === 'determiner' ||
                p === 'noun' || p === 'noun.' || p === 'n.' || p === 'subst.' || p === 'subst' || p === 'substantiv' ||
                p === 'adv.' || p === 'adv' || p === 'adverb' ||
                p === 'adj.' || p === 'adj' || p === 'adjective' || p === 'adjektiv') {
                return true;
            }
            if (p.indexOf('art') === 0 || p.indexOf('pron') === 0 || p.indexOf('det') === 0 || p.indexOf('noun') === 0 || p.indexOf('subst') === 0) {
                return true;
            }
            return false;
        }

        /** @param {HTMLElement} span */
        function getWordPOS(span) {
            if (!span) return "";
            var td = findTokenData(span);
            if (td && td.pos) return td.pos;
            if (td && td.row_ids && td.row_ids.length > 0) {
                for (var i = 0; i < td.row_ids.length; i++) {
                    var tr = findTableRowById(td.row_ids[i]);
                    if (tr) {
                        var posCell = (tr.querySelector('td.col-pos'));
                        if (posCell) {
                            var text = (posCell.textContent || posCell.innerText || "").trim();
                            if (text) return text;
                        }
                    }
                }
            }
            return "";
        }
        window.getWordPOS = getWordPOS;

        function collectBoundSeparableVisuals(td) {
            var boundMap = td && td.bound_visual_idxs_by_row;
            if (!boundMap || typeof boundMap !== 'object') return null;
            var result = {};
            var count = 0;
            var rowIds = td.row_ids || [];
            for (var r = 0; r < rowIds.length; r++) {
                var list = boundMap[String(rowIds[r])];
                if (!Array.isArray(list)) continue;
                for (var i = 0; i < list.length; i++) {
                    result[String(list[i])] = true;
                    count++;
                }
            }
            return count > 0 ? result : null;
        }

        /** @param {HTMLElement} span */
        function findSeparablePartnerSpans(span) {
            if (!span || !span.classList || !span.classList.contains('word')) return span ? [span] : [];
            var td = findTokenData(span);
            if (!td || !td.row_ids || td.row_ids.length === 0) return [span];

            var spanPos = (td && td.pos) ? td.pos : getWordPOS(span);
            if (isNonVerbalPartOfSpeech(spanPos)) {
                return [span];
            }

            var boundVisuals = collectBoundSeparableVisuals(td);
            if (boundVisuals) {
                var boundPartners = [span];
                for (var b = 0; b < tokenSpans.length; b++) {
                    var cand = tokenSpans[b];
                    if (cand === span) continue;
                    var candIdx = String(cand.getAttribute('data-word-idx'));
                    if (boundVisuals[candIdx] && boundPartners.indexOf(cand) === -1) {
                        boundPartners.push(cand);
                    }
                }
                return boundPartners;
            }

            var isSpanSeparableCandidate = span.classList.contains('highlight-purple') ||
                (td && td.token_order && String(td.token_order).indexOf('+') !== -1);

            if (!isSpanSeparableCandidate) {
                var isMultiToken = false;
                for (var r = 0; r < td.row_ids.length; r++) {
                    var tr = findTableRowById(td.row_ids[r]);
                    if (tr) {
                        var infCell = (tr.querySelector('td.col-inflected'));
                        var infText = infCell ? (infCell.textContent || infCell.innerText || '').trim() : '';
                        if (infText.indexOf(' ') !== -1 || infText.indexOf('+') !== -1) {
                            isMultiToken = true;
                            break;
                        }
                    }
                }
                if (!isMultiToken) {
                    return [span];
                }
            }

            var partners = [span];
            var targetRowIds = td.row_ids;
            for (var k = 0; k < tokenSpans.length; k++) {
                var otherSpan = tokenSpans[k];
                if (otherSpan === span) continue;
                var otd = findTokenData(otherSpan);
                if (!otd || !otd.row_ids || otd.row_ids.length === 0) continue;

                var otherPos = (otd && otd.pos) ? otd.pos : getWordPOS(otherSpan);
                if (isNonVerbalPartOfSpeech(otherPos)) continue;

                var isOtherSeparableCandidate = otherSpan.classList.contains('highlight-purple') ||
                    (otd && otd.token_order && String(otd.token_order).indexOf('+') !== -1);

                if (!isOtherSeparableCandidate) {
                    var otherMulti = false;
                    for (var r = 0; r < otd.row_ids.length; r++) {
                        var tr = findTableRowById(otd.row_ids[r]);
                        if (tr) {
                            var infCell = (tr.querySelector('td.col-inflected'));
                            var infText = infCell ? (infCell.textContent || infCell.innerText || '').trim() : '';
                            if (infText.indexOf(' ') !== -1 || infText.indexOf('+') !== -1) {
                                otherMulti = true;
                                break;
                            }
                        }
                    }
                    if (!otherMulti) continue;
                }

                var shared = false;
                var spanSent = span.getAttribute('data-sentence-idx');
                var otherSent = otherSpan.getAttribute('data-sentence-idx');
                var sameSent = (spanSent && otherSent)
                    ? (spanSent === otherSent)
                    : (otd.sentence_idx === undefined || td.sentence_idx === undefined || String(otd.sentence_idx) === String(td.sentence_idx));
                if (sameSent) {
                    for (var r = 0; r < targetRowIds.length; r++) {
                        if (otd.row_ids.indexOf(targetRowIds[r]) !== -1) {
                            shared = true;
                            break;
                        }
                    }
                }
                if (shared && partners.indexOf(otherSpan) === -1) {
                    partners.push(otherSpan);
                }
            }
            return partners;
        }

        /** @param {HTMLElement} span */
        function findRelatedTokenSpans(span) {
            var sepPartners = findSeparablePartnerSpans(span);
            return sepPartners.length > 0 ? sepPartners : [span];
        }

        /** @param {HTMLElement} tr */
        function getRowGroupIds(tr) {
            if (!tr) return [];
            var ids = [String(tr.getAttribute('data-row-id'))];
            var allAttr = tr.getAttribute('data-all-row-ids');
            if (allAttr) {
                var parts = allAttr.split(',');
                for (var i = 0; i < parts.length; i++) {
                    var p = parts[i].trim();
                    if (p && ids.indexOf(p) === -1) ids.push(p);
                }
            }
            return ids;
        }
        /** @param {HTMLElement} tr */
        function getExtraRowIds(tr) { return getRowGroupIds(tr).slice(1); }
        window.getRowGroupIds = getRowGroupIds;
        window.getExtraRowIds = getExtraRowIds;

        // Legacy pre-20261002 Master Overview highlight cutoff removed (Owner Item 2A);
        // keep stable export returning false for unified highlighting across all ZIDs.
        function isLegacyOverviewContext() {
            return false;
        }
        window.isLegacyOverviewContext = isLegacyOverviewContext;

        /** @param {Record<string,boolean>} ctx */
        function decideTokenClickAction(ctx) {
            var isTableSelectedToken = !!(ctx.isRowSelected && !ctx.isRowBackedByActiveToken);
            var shouldDeselect = ctx.hasActiveTokens
                ? !!(ctx.isInActiveSelections || ctx.isTokenPinned || isTableSelectedToken || ctx.isOrphanSelected)
                : !!(ctx.isVisuallyActive || ctx.isRowSelected || ctx.isLemmaSelected || ctx.isInActiveSelections || ctx.isTokenPinned || ctx.isOrphanSelected);
            return { shouldDeselect: shouldDeselect, isTableSelectedToken: isTableSelectedToken };
        }
        window.decideTokenClickAction = decideTokenClickAction;

        /** @param {HTMLElement|null} span @returns {Token|null} */
        function findTokenData(span) {
            if (!span) return null;
            var wordIdx = parseInt(String(span.getAttribute('data-word-idx') || span.getAttribute('data-order') || span.getAttribute('data-token-order')), 10);
            var spanText = (span.getAttribute('data-word') || span.textContent || '').trim().toLowerCase();
            var rawSent = parseInt(String(span.getAttribute('data-sentence-idx')), 10);
            var spanSent = isNaN(rawSent) ? null : rawSent;

            /** @param {VocabularyRow} wObj @param {WorkspaceCard} card */
            function resolveSent(wObj, card) {
                if (spanSent !== null) return spanSent;
                var w = parseInt(String(wObj.sentence_idx), 10);
                if (!isNaN(w)) return w;
                return (card && card.sentence_idx > 0) ? card.sentence_idx : null;
            }

            for (var i = 0; i < tokenMap.length; i++) {
                var t = tokenMap[i];
                if (t.visual_idx === wordIdx || t.token_order === wordIdx) {
                    return t;
                }
            }
            if (window.AppState && window.AppState.sentenceCards) {
                var cards = window.AppState.sentenceCards;
                for (var c = 0; c < cards.length; c++) {
                    var words = cards[c].words || [];
                    for (var w = 0; w < words.length; w++) {
                        var wObj = words[w];
                        var wOrder = wObj.token_order !== undefined ? wObj.token_order : wObj.row_id;
                        if (wOrder === wordIdx || wObj.row_id === wordIdx) {
                            return {
                                text: wObj.word,
                                lemma: wObj.lemma,
                                visual_idx: wOrder,
                                token_order: wOrder,
                                row_ids: [wObj.row_id],
                                atomic_row_ids: [wObj.row_id],
                                is_word: true,
                                sentence_idx: resolveSent(wObj, cards[c])
                            };
                        }
                    }
                }
                if (spanText) {
                    var candidates = [];
                    var seenRowIds = {};
                    for (var c = 0; c < cards.length; c++) {
                        var words = cards[c].words || [];
                        for (var w = 0; w < words.length; w++) {
                            var wObj = words[w];
                            if (wObj.word && wObj.word.trim().toLowerCase() === spanText) {
                                if (spanSent === null || String(wObj.sentence_idx) === String(spanSent)) {
                                    if (!seenRowIds[wObj.row_id]) {
                                        seenRowIds[wObj.row_id] = true;
                                        var wOrder = wObj.token_order !== undefined ? wObj.token_order : wObj.row_id;
                                        candidates.push({
                                            text: wObj.word,
                                            lemma: wObj.lemma,
                                            visual_idx: wOrder,
                                            token_order: wOrder,
                                            row_ids: [wObj.row_id],
                                            atomic_row_ids: [wObj.row_id],
                                            is_word: true,
                                            sentence_idx: resolveSent(wObj, cards[c])
                                        });
                                    }
                                }
                            }
                        }
                    }
                    if (candidates.length === 1) {
                        return candidates[0];
                    }
                }
            }
            if (spanText) {
                var rows = (document.querySelectorAll('#lemma-table tbody tr[data-row-id]'));
                var matchedRows = [];
                for (var r = 0; r < rows.length; r++) {
                    var tr = rows[r];
                    var rId = parseInt(String(tr.getAttribute('data-row-id')), 10);
                    var srcInfCell = (tr.querySelector('td[data-col="WordSourceInflectedForm"]'));
                    var srcCell = (tr.querySelector('td[data-col="WordSource"]'));
                    var t1 = (srcInfCell ? (srcInfCell.textContent || '') : '').trim().toLowerCase();
                    var t2 = (srcCell ? (srcCell.textContent || '') : '').trim().toLowerCase();
                    if (t1 === spanText || t2 === spanText) {
                        matchedRows.push({
                            text: spanText,
                            lemma: t2 || t1,
                            visual_idx: wordIdx,
                            token_order: wordIdx,
                            row_ids: [rId],
                            atomic_row_ids: [rId],
                            is_word: true,
                            sentence_idx: spanSent
                        });
                    }
                }
                if (matchedRows.length === 1) {
                    return matchedRows[0];
                }
            }
            return null;
        }

        /** @param {number|string} wordIdx */
        function findTokenDataByVisualIdx(wordIdx) {
            wordIdx = parseInt(String(wordIdx), 10);
            for (var i = 0; i < tokenMap.length; i++) {
                if (tokenMap[i].visual_idx === wordIdx) {
                    return tokenMap[i];
                }
            }
            return null;
        }

        /** @param {number} visualIdx */
        function isTokenInActiveSelections(visualIdx) {
            var list = getVisibleActiveTokenSelections();
            visualIdx = parseInt(String(visualIdx), 10);
            for (var i = 0; i < list.length; i++) {
                if (list[i].visual_idx === visualIdx) {
                    return true;
                }
            }
            return false;
        }

        /** @param {string} rowIdStr @param {Object<string, boolean>} excludedVisualIdxsMap */
        function isRowStillNeededByOtherActiveTokens(rowIdStr, excludedVisualIdxsMap) {
            var list = getVisibleActiveTokenSelections();
            if (!list.length) return false;
            var targetRowIdInt = parseInt(String(rowIdStr), 10);

            var relevantRowIds = {};
            relevantRowIds[String(rowIdStr)] = true;
            if (!isNaN(targetRowIdInt)) relevantRowIds[String(targetRowIdInt)] = true;

            var rows = (typeof tableRows !== 'undefined' && tableRows && tableRows.length > 0)
                ? tableRows
                : (document.querySelectorAll('#lemma-table tbody tr[data-row-id], #lemma-table tr[data-row-id]'));
            if (rows && rows.length > 0) {
                for (var i = 0; i < rows.length; i++) {
                    var tr = rows[i];
                    var trGroup = getRowGroupIds(tr);
                    var containsTarget = false;
                    for (var g = 0; g < trGroup.length; g++) {
                        if (trGroup[g] === String(rowIdStr) || (!isNaN(targetRowIdInt) && parseInt(String(trGroup[g]), 10) === targetRowIdInt)) {
                            containsTarget = true;
                            break;
                        }
                    }
                    if (containsTarget) {
                        for (var g = 0; g < trGroup.length; g++) {
                            relevantRowIds[trGroup[g]] = true;
                        }
                    }
                }
            }

            for (var a = 0; a < list.length; a++) {
                var item = list[a];
                if (excludedVisualIdxsMap && excludedVisualIdxsMap[String(item.visual_idx)]) continue;
                var td = findTokenDataByVisualIdx ? findTokenDataByVisualIdx(Number(item.visual_idx)) : null;
                if (!td) {
                    var s = (document.querySelector('span[data-word-idx="' + item.visual_idx + '"]'));
                    if (s) td = findTokenData(s);
                }
                var atomics = td ? ((td.atomic_row_ids !== undefined) ? td.atomic_row_ids : (td.row_ids || [])) : [];
                for (var r = 0; r < atomics.length; r++) {
                    if (relevantRowIds[String(atomics[r])]) {
                        return true;
                    }
                }
            }
            return false;
        }
        window.isRowStillNeededByOtherActiveTokens = isRowStillNeededByOtherActiveTokens;

        function cloneActiveTokens(list) {
            return JSON.parse(JSON.stringify(list || []));
        }

        function activeTokensSignature(list) {
            return JSON.stringify((list || []).map(function(item) {
                return [
                    Number(item.visual_idx),
                    item.sentence_idx == null ? null : Number(item.sentence_idx),
                    item.card_sentence_idx == null ? null : Number(item.card_sentence_idx),
                    item.token_order == null ? '' : String(item.token_order),
                    item.atomic_id == null ? null : item.atomic_id,
                    String(item.lemma || '')
                ];
            }));
        }

        function saveActiveTokenFocus() {
            if (stateClient) stateClient.save();
        }

        function settleActiveTokenDrag(shouldSave) {
            if (!isTokenDragSelecting) return false;
            var beforeSig = activeTokensSignature(initialActiveTokenSelections);
            var afterSig = activeTokensSignature(window.AppState && window.AppState.activeTokenSelections);
            isTokenDragSelecting = false;
            initialActiveTokenSelections = null;
            initialOrphanWordIdxsMap = null;
            mousedownTargetSpan = null;
            tokenDragStartIdx = -1;
            tokenDragLastIdx = -1;
            var lt = document.getElementById('lemma-table');
            if (lt) lt.classList.remove('kw-table-dragging');
            if (shouldSave !== false && beforeSig !== afterSig) {
                saveActiveTokenFocus();
            }
            return true;
        }
        window.settleActiveTokenDrag = settleActiveTokenDrag;

        function isCompoundOnlyRestoredItem(item) {
            return Array.isArray(item.atomic_row_ids) && item.atomic_row_ids.length === 0;
        }

        function restoredSelectionRowIds(item) {
            if (Array.isArray(item.atomic_row_ids)) return item.atomic_row_ids;
            return Array.isArray(item.row_ids) ? item.row_ids : [];
        }

        function markRestoredOrphanIndex(item) {
            if (item.visual_idx !== undefined && item.visual_idx !== null) {
                selectedOrphanWordIdxsMap[String(item.visual_idx)] = true;
            }
        }

        function isDerivedOrphanTokenItem(item, manifestByVidx) {
            if (!item || item.visual_idx === undefined || item.visual_idx === null) return false;
            if (Array.isArray(item.atomic_row_ids)) return item.atomic_row_ids.length === 0;
            var tok = manifestByVidx && manifestByVidx[String(item.visual_idx)];
            if (tok && Array.isArray(tok.atomic_row_ids)) return tok.atomic_row_ids.length === 0;
            return (!item.row_ids || item.row_ids.length === 0) && (item.atomic_id === null || item.atomic_id === undefined);
        }

        function rebuildOrphanWordIdxsMap(manifestByVidx) {
            var next = {};
            var byVidx = manifestByVidx;
            if (!byVidx) {
                byVidx = {};
                for (var m = 0; m < tokenMap.length; m++) {
                    byVidx[String(tokenMap[m].visual_idx)] = tokenMap[m];
                }
            }
            var list = getVisibleActiveTokenSelections(byVidx);
            for (var i = 0; i < list.length; i++) {
                if (isDerivedOrphanTokenItem(list[i], byVidx)) {
                    next[String(list[i].visual_idx)] = true;
                }
            }
            selectedOrphanWordIdxsMap = next;
            return next;
        }

        function restoreActiveTokenFocus() {
            if (!Array.isArray(window.AppState.restoredActiveTokens)) {
                rebuildOrphanWordIdxsMap();
                return;
            }
            window.AppState.activeTokenSelections = window.AppState.restoredActiveTokens;
            delete window.AppState.restoredActiveTokens;
            selectedOrphanWordIdxsMap = {};
            getVisibleActiveTokenSelections().forEach(restorePendingTokenSelection);
        }

        function markRestoredSelection(rowId) {
            if (rowId !== null && rowId !== undefined) selectedRowIdsMap[String(rowId)] = true;
        }

        function applyRestoredTokenRows(item) {
            if (window.__CONFIG__ && window.__CONFIG__.state_authority === 'sqlite') return;
            markRestoredSelection(item.atomic_id);
            restoredSelectionRowIds(item).forEach(markRestoredSelection);
        }

        function restorePendingTokenSelection(item) {
            if (isCompoundOnlyRestoredItem(item)) {
                markRestoredOrphanIndex(item);
                return;
            }
            applyRestoredTokenRows(item);
        }

        function clearActiveCardTokenSelections() {
            var activeSentIdx = getActiveCardSentenceIdx();
            selectedOrphanWordIdxsMap = {};
            if (!window.AppState || !Array.isArray(window.AppState.activeTokenSelections)) return false;
            var before = window.AppState.activeTokenSelections.length;
            if (activeSentIdx === null || activeSentIdx === undefined) {
                window.AppState.activeTokenSelections = [];
            } else {
                window.AppState.activeTokenSelections = window.AppState.activeTokenSelections.filter(function(item) {
                    return !isTokenForActiveCard(item, activeSentIdx);
                });
            }
            return window.AppState.activeTokenSelections.length !== before;
        }

        function clearTokenSelections() {
            if (!workspaceCommandsReady()) return;
            clearActiveCardTokenSelections();
            saveActiveTokenFocus();
        }

        /** @param {number|string} rowId */
        function pruneActiveTokensByRowOrLemma(rowId) {
            if (!window.AppState || !window.AppState.activeTokenSelections || window.AppState.activeTokenSelections.length === 0) return;
            var rStr = (rowId !== undefined && rowId !== null) ? String(rowId) : null;
            if (!rStr) return;
            var activeSentIdx = getActiveCardSentenceIdx();
            var beforeCount = window.AppState.activeTokenSelections.length;
            window.AppState.activeTokenSelections = window.AppState.activeTokenSelections.filter(function(item) {
                if (!isTokenForActiveCard(item, activeSentIdx)) return true;
                if (item.atomic_id !== undefined && item.atomic_id !== null && String(item.atomic_id) === rStr) return false;
                if (item.row_id !== undefined && item.row_id !== null && String(item.row_id) === rStr) return false;
                if (item.row_ids && item.row_ids.some(function(id) { return String(id) === rStr; })) return false;
                if (item.atomic_row_ids && item.atomic_row_ids.some(function(id) { return String(id) === rStr; })) return false;
                return true;
            });
            rebuildOrphanWordIdxsMap();
            if (window.AppState.activeTokenSelections.length !== beforeCount && typeof saveActiveTokenFocus === 'function') {
                saveActiveTokenFocus();
            }
        }
        window.pruneActiveTokensByRowOrLemma = pruneActiveTokensByRowOrLemma;

        /** @param {HTMLElement} span */
        function addTokenToActiveSelections(span) {
            if (!workspaceCommandsReady()) return;
            if (!window.AppState) window.AppState = {rows: {}, selectedOccurrences: {}, overviewSelections: {}, activeTokenSelections: []};
            if (!window.AppState.activeTokenSelections) window.AppState.activeTokenSelections = [];
            var activeCardSentIdx = getActiveCardSentenceIdx();
            var relatedSpans = findRelatedTokenSpans(span);
            for (var i = 0; i < relatedSpans.length; i++) {
                var s = relatedSpans[i];
                var td = findTokenData(s);
                var vIdx = td ? td.visual_idx : parseInt(String(s.getAttribute('data-word-idx')), 10);
                if (isNaN(Number(vIdx))) continue;
                var exists = false;
                for (var j = 0; j < window.AppState.activeTokenSelections.length; j++) {
                    var existing = window.AppState.activeTokenSelections[j];
                    if (existing.visual_idx === vIdx && isTokenForActiveCard(existing, activeCardSentIdx)) {
                        exists = true;
                        break;
                    }
                }
                if (!exists) {
                    var sIdx = (td && td.sentence_idx !== undefined && !isNaN(Number(td.sentence_idx))) ? td.sentence_idx : null;
                    if (sIdx === null) {
                        var chunkEl = (s.closest && s.closest('.kw-sentence-chunk, [data-sentence-idx]')) || s.parentElement;
                        if (chunkEl && chunkEl.getAttribute) {
                            var cSent = parseInt(String(chunkEl.getAttribute('data-sentence-idx')), 10);
                            if (!isNaN(cSent)) sIdx = cSent;
                        }
                    }
                    if (sIdx === null) {
                        var sAttr = s.getAttribute('data-sentence-idx');
                        if (sAttr) {
                            var sNum = parseInt(String(sAttr), 10);
                            if (!isNaN(sNum)) sIdx = sNum;
                        }
                    }
                    if (sIdx === null && window.WorkspaceTabs && typeof window.WorkspaceTabs.getActiveCard === 'function') {
                        var ac = window.WorkspaceTabs.getActiveCard();
                        if (ac && ac.sentence_idx !== undefined && !isNaN(ac.sentence_idx)) sIdx = ac.sentence_idx;
                    }
                    var tOrder = (td && td.token_order !== undefined) ? td.token_order : (s.getAttribute('data-token-order') || '');
                    var hasExplicitAtomicRows = !!(td && td.atomic_row_ids !== undefined && td.atomic_row_ids !== null);
                    var aId = (td && td.atomic_id !== undefined)
                        ? td.atomic_id
                        : (hasExplicitAtomicRows
                            ? (td.atomic_row_ids.length > 0 ? td.atomic_row_ids[0] : null)
                            : ((td && td.row_ids && td.row_ids.length > 0) ? td.row_ids[0] : null));
                    var lem = (td && td.lemma)
                        ? td.lemma
                        : ((hasExplicitAtomicRows && td.atomic_row_ids.length === 0) ? '' : (getWordLemma(s) || ''));
                    var rIds = (td && td.row_ids) ? td.row_ids.slice() : ((aId !== null && aId !== undefined) ? [aId] : []);
                    var entry = {
                        visual_idx: vIdx,
                        sentence_idx: sIdx,
                        token_order: tOrder,
                        atomic_id: aId,
                        lemma: lem,
                        atomic_row_ids: td && td.atomic_row_ids !== undefined ? td.atomic_row_ids.slice() : rIds.slice(),
                        row_ids: rIds
                    };
                    if (activeCardSentIdx !== null && activeCardSentIdx !== undefined && !isNaN(Number(activeCardSentIdx))) {
                        entry.card_sentence_idx = Number(activeCardSentIdx);
                    }
                    window.AppState.activeTokenSelections.push(entry);
                }
            }
            if (!isTokenDragSelecting) {
                saveActiveTokenFocus();
            }
        }

        /** @param {HTMLElement} span */
        function removeTokenFromActiveSelections(span) {
            if (!workspaceCommandsReady()) return;
            if (!window.AppState || !window.AppState.activeTokenSelections) return;
            var activeCardSentIdx = getActiveCardSentenceIdx();
            var relatedSpans = findRelatedTokenSpans(span);
            var vIdxsToRemove = {};
            for (var i = 0; i < relatedSpans.length; i++) {
                var s = relatedSpans[i];
                var td = findTokenData(s);
                var vIdx = td ? td.visual_idx : parseInt(String(s.getAttribute('data-word-idx')), 10);
                if (!isNaN(Number(vIdx))) {
                    vIdxsToRemove[String(vIdx)] = true;
                    delete selectedOrphanWordIdxsMap[String(vIdx)];
                }
            }
            window.AppState.activeTokenSelections = window.AppState.activeTokenSelections.filter(function(item) {
                return !(vIdxsToRemove[String(item.visual_idx)] && isTokenForActiveCard(item, activeCardSentIdx));
            });
            if (!isTokenDragSelecting) {
                saveActiveTokenFocus();
            }
        }

        window.findTokenDataByVisualIdx = findTokenDataByVisualIdx;
        window.isTokenInActiveSelections = isTokenInActiveSelections;
        window.clearTokenSelections = clearTokenSelections;
        window.addTokenToActiveSelections = addTokenToActiveSelections;
        window.removeTokenFromActiveSelections = removeTokenFromActiveSelections;
        window.saveActiveTokenFocus = saveActiveTokenFocus;
        window.restoreActiveTokenFocus = restoreActiveTokenFocus;

        /** @param {HTMLElement} span */
        function getRawRowTranslations(span) {
            var tokenData = findTokenData(span);
            if (!tokenData || !tokenData.row_ids || tokenData.row_ids.length === 0) {
                return [];
            }
            var translations = [];
            for (var j = 0; j < tokenData.row_ids.length; j++) {
                var rowId = tokenData.row_ids[j];
                var tr = findTableRowById(rowId);
                if (tr) {
                    var tds = tr.getElementsByTagName('td');
                    for (var m = 0; m < tds.length; m++) {
                        if (isTranslationColumnCell(tds[m])) {
                            if ( (tds[m].querySelector('.skeleton-loader')) ||  (tds[m].querySelector('[data-pending="true"]')) || tds[m].classList.contains('skeleton-loader')) {
                                continue;
                            }
                            var trans = tds[m].textContent || tds[m].innerText || "";
                            trans = trans.trim();
                            if (trans.endsWith('...') && !tds[m].hasAttribute('data-provenance')) {
                                continue;
                            }
                            if (trans && translations.indexOf(trans) === -1) {
                                translations.push(trans);
                            }
                        }
                    }
                }
            }
            return translations;
        }

        /** @param {string} lemma @param {string} spanClean */
        function isMatchingSubTokenLemma(lemma, spanClean) {
            if (!lemma || !spanClean) return false;
            var l = lemma.toLowerCase().trim();
            var s = spanClean.toLowerCase().trim();
            if (l === s) return true;
            if (l.indexOf(s) !== -1 || s.indexOf(l) !== -1) return true;
            if (l.length >= 4 && s.length >= 4) {
                var stemLen = Math.min(l.length, s.length, 5);
                if (l.substring(0, stemLen) === s.substring(0, stemLen)) {
                    return true;
                }
            }
            return false;
        }

        /** @param {HTMLElement} span @param {HTMLElement[]} group */
        function getSpanSpecificTranslation(span, group) {
            if (!group) group = findCompoundSiblingSpans(span);
            var tokenData = findTokenData(span);
            if (!tokenData || !tokenData.row_ids || tokenData.row_ids.length === 0) {
                return "";
            }

            if (!group || group.length <= 1) {
                var raw = getRawRowTranslations(span);
                return raw.join(' ');
            }

            var spanClean = (span.getAttribute('data-lower-clean') || span.getAttribute('data-original-text') || span.textContent || "").trim().toLowerCase();

            var otherSpansClean = [];
            if (group && group.length > 1) {
                for (var i = 0; i < group.length; i++) {
                    if (group[i] !== span) {
                        var otherClean = (group[i].getAttribute('data-lower-clean') || group[i].getAttribute('data-original-text') || group[i].textContent || "").trim().toLowerCase();
                        if (otherClean) otherSpansClean.push(otherClean);
                    }
                }
            }

            var specificTranslations = [];
            var compoundTranslations = [];

            for (var j = 0; j < tokenData.row_ids.length; j++) {
                var rowId = tokenData.row_ids[j];
                var tr = findTableRowById(rowId);
                if (!tr) continue;

                var tds = tr.getElementsByTagName('td');
                var lemma = "";
                var trans = "";
                for (var m = 0; m < tds.length; m++) {
                    var col = tds[m].getAttribute('data-col');
                    if (col === getConfiguredLemmaColName() || col === 'WordSource') {
                        lemma = (tds[m].textContent || tds[m].innerText || "").trim();
                    } else if (col === getConfiguredTransColName() || col === 'WordDestination') {
                        if ( (tds[m].querySelector('.skeleton-loader')) ||  (tds[m].querySelector('[data-pending="true"]')) || tds[m].classList.contains('skeleton-loader')) {
                            trans = "";
                        } else {
                            var tStr = (tds[m].textContent || tds[m].innerText || "").trim();
                            if (tStr.endsWith('...') && !tds[m].hasAttribute('data-provenance')) {
                                trans = "";
                            } else {
                                trans = tStr;
                            }
                        }
                    }
                }

                if (!trans) continue;

                var lemmaClean = lemma.toLowerCase();
                var isFullCompoundLemma = (lemmaClean.indexOf('-') !== -1 || lemmaClean.indexOf('_') !== -1 || lemmaClean.indexOf(' ') !== -1 || lemmaClean.indexOf('/') !== -1 || lemmaClean.indexOf('.') !== -1 || lemmaClean.indexOf(':') !== -1);

                if (isFullCompoundLemma) {
                    if (compoundTranslations.indexOf(trans) === -1) {
                        compoundTranslations.push(trans);
                    }
                } else {
                    var matchesThis = isMatchingSubTokenLemma(lemmaClean, spanClean);
                    var matchesOther = false;
                    if (group && group.length > 1) {
                        for (var o = 0; o < otherSpansClean.length; o++) {
                            if (isMatchingSubTokenLemma(lemmaClean, otherSpansClean[o])) {
                                matchesOther = true;
                                break;
                            }
                        }
                    }

                    if (matchesThis && !matchesOther) {
                        if (specificTranslations.indexOf(trans) === -1) {
                            specificTranslations.push(trans);
                        }
                    }
                }
            }

            if (specificTranslations.length > 0) {
                return specificTranslations.join(' ');
            }

            // 2. If compound is a group and there is a shared multi-part translation
            if (group.length > 1) {
                var spanIdx = -1;
                for (var i = 0; i < group.length; i++) {
                    if (group[i] === span) {
                        spanIdx = i;
                        break;
                    }
                }

                var rowTranslations = getRawRowTranslations(span);

                if (rowTranslations.length === group.length && spanIdx >= 0 && spanIdx < rowTranslations.length) {
                    return rowTranslations[spanIdx];
                }

                if (rowTranslations.length === 1) {
                    var singleTrans = rowTranslations[0];
                    var parts = singleTrans.indexOf(',') !== -1 ? singleTrans.split(',') : (singleTrans.indexOf('_') !== -1 ? singleTrans.split('_') : []);
                    parts = parts.map(function(p) { return p.trim(); }).filter(function(p) { return p.length > 0; });
                    if (parts.length === group.length && spanIdx >= 0 && spanIdx < parts.length) {
                        return parts[spanIdx];
                    }
                    if (spanIdx === 0) {
                        return singleTrans;
                    } else {
                        return "";
                    }
                }
            }

            var raw = getRawRowTranslations(span);
            return raw.join(' ');
        }

        /** @param {HTMLElement} span */
        function getWordTranslation(span) {
            var group = findCompoundSiblingSpans(span);
            if (group.length > 1) {
                var t = getSpanSpecificTranslation(span, group);
                if (t) return t;
            }

            var raw = getRawRowTranslations(span);
            return raw.join(' ');
        }

        /** @param {HTMLElement} span @param {boolean} toTranslation @param {boolean=} forceCompound */
        function flipWord(span, toTranslation, forceCompound) {
            if (!span) return;
            var group = findCompoundSiblingSpans(span);
            var targets = [span];

            if (forceCompound === true) {
                targets = group;
            } else if (forceCompound === false) {
                targets = [span];
            } else {
                // Default logic: flip full compound ONLY if the compound is already fully selected
                if (group.length > 1) {
                    var allSelected = true;
                    for (var g = 0; g < group.length; g++) {
                        var gSpan = group[g];
                        var hasHighlight = gSpan.classList.contains('highlight-orange-active') || gSpan.classList.contains('highlight-purple-active');
                        var gTd = findTokenData(gSpan);
                        var compoundRowSelected = false;
                        if (gTd && gTd.compound_row_ids) {
                            for (var c = 0; c < gTd.compound_row_ids.length; c++) {
                                if (selectedRowIdsMap.hasOwnProperty(String(gTd.compound_row_ids[c]))) {
                                    compoundRowSelected = true;
                                    break;
                                }
                            }
                        }
                        if (!hasHighlight && !compoundRowSelected) {
                            allSelected = false;
                            break;
                        }
                    }
                    if (allSelected) {
                        targets = group;
                    }
                }
            }

            for (var i = 0; i < targets.length; i++) {
                var s = targets[i];
                if (!s.getAttribute('data-original-text')) {
                    s.setAttribute('data-original-text', String(s.textContent || s.innerText || ""));
                }
                var isFlipped = s.classList.contains('flipped');

                if (toTranslation) {
                    if (!isFlipped) {
                        var trans = getSpanSpecificTranslation(s, group);
                        if (trans !== undefined && trans !== null && trans.trim().length > 0 && !trans.trim().endsWith('...')) {
                            s.classList.add('flipped');
                            s.textContent = trans;
                        } else {
                            s.textContent = s.getAttribute('data-original-text');
                        }
                    }
                } else {
                    if (isFlipped) {
                        s.classList.remove('flipped');
                        s.textContent = s.getAttribute('data-original-text');
                    }
                }
                s.style.display = '';
            }

            // Manage delimiters between sibling spans in the compound group
            for (var j = 0; j < group.length - 1; j++) {
                var currSpan = group[j];
                var nextSpan = (group[j + 1]);
                var delimNode = currSpan.nextSibling;
                if (delimNode && isCompoundDelimiterNode(delimNode)) {
                    if (delimNode._origVal === undefined) {
                        delimNode._origVal = delimNode.nodeValue || "";
                    }
                    delimNode.nodeValue = delimNode._origVal;
                }
            }
        }

        var audioLmbPlay = Boolean(window.__CONFIG__ && window.__CONFIG__.audio_lmb_play);
        var audioLmbSource = ((window.__CONFIG__ && window.__CONFIG__.audio_lmb_source) || "lemma");
        var audioLmbChainMode = ((window.__CONFIG__ && window.__CONFIG__.audio_lmb_chain_mode) || "joined");
        var audioSourceRangeMode = ((window.__CONFIG__ && window.__CONFIG__.audio_source_range_mode) || "all");
        var audioTableRangeMode = ((window.__CONFIG__ && window.__CONFIG__.audio_table_range_mode) || "none");
        var audioRmbPlay = Boolean(window.__CONFIG__ && window.__CONFIG__.audio_rmb_play);
        var audioRmbChainMode = ((window.__CONFIG__ && window.__CONFIG__.audio_rmb_chain_mode) || "separate");
        var audioRmbSource = ((window.__CONFIG__ && window.__CONFIG__.audio_rmb_source) || "word_translation");
        var audioPlaybackEngine = ((window.__CONFIG__ && window.__CONFIG__.audio_playback_engine) || "anki_tts_cli");
        var audioAnkiTtsCli = ((window.__CONFIG__ && window.__CONFIG__.audio_anki_tts_cli) || "");
        var audioPythonExe = ((window.__CONFIG__ && window.__CONFIG__.audio_python_exe) || "");

        var browserAudio = null;
        var browserSpeech = null;
        function audioCallbacks() {
            return {
                onState: function (detail) {
                    window.dispatchEvent(new CustomEvent('desk-audio-state', { detail: detail }));
                },
                onError: function (message) {
                    window.showToast('Audio failed: ' + message + '. Click again to retry.', 'error');
                }
            };
        }
        function clientAudio() {
            if (browserAudio) return browserAudio;
            var cb = audioCallbacks();
            browserAudio = new window.DeskAudioPlayback({
                url: function () { return resolveBackendUrl('/api/v1/audio/synthesize'); },
                token: function () { return getApiToken(); },
                onState: cb.onState,
                onError: cb.onError
            });
            window.audioPlayback = browserAudio;
            return browserAudio;
        }
        function browserSpeechAudio() {
            if (browserSpeech) return browserSpeech;
            browserSpeech = new window.DeskBrowserSpeechPlayback(audioCallbacks());
            window.audioPlayback = browserSpeech;
            return browserSpeech;
        }
        function effectiveAudioPlaybackEngine() {
            var cfg = window.__CONFIG__ || {};
            var raw = cfg.audio_playback_engine || bootstrapUiConfig().audio_playback_engine || audioPlaybackEngine;
            return String(raw || 'anki_tts_cli').trim().toLowerCase();
        }
        if (!window.__kwAudioPagehideBound) {
            window.__kwAudioPagehideBound = true;
            window.addEventListener('pagehide', function () {
                if (browserAudio) browserAudio.cancel();
                if (browserSpeech) browserSpeech.cancel();
            });
        }

        /** @param {string} text @param {string} lang */
        function playAudio(text, lang) {
            if (!text || !lang) return;
            var clean = sanitizeSpokenText(text);
            if (!clean) return;
            if (effectiveAudioPlaybackEngine() === 'browser_tts') {
                if (browserAudio) browserAudio.cancel();
                browserSpeechAudio().play(clean, lang);
                return;
            }
            if (browserSpeech) browserSpeech.cancel();
            if (isServerDisabled()) {
                window.showToast('Audio unavailable: server interaction is disabled', 'warning');
                return;
            }
            if (window.ahkCall && audioAnkiTtsCli && audioPythonExe) {
                var sanitizedText = clean.replace(/\r?\n|\r/g, ' ');
                var escapedText = sanitizedText.replace(/\\/g, '\\\\').replace(/"/g, '\\"');
                try {
                    window.ahkCall('play', audioPythonExe + "\\n" + audioAnkiTtsCli + "\\n" + lang + "\\n" + escapedText);
                } catch(e) {
                    // Non-fatal: AHK host audio bridge may be absent or disconnected.
                    console.debug("[AHK] Host audio playback call failed:", e);
                }
            } else {
                clientAudio().play(clean, lang);
            }
        }
        window.playAudio = playAudio;

        function isPendingTranslationCell(cell) {
            if (!cell) return true;
            if (cell.getAttribute('data-pending') === 'true') return true;
            if (cell.classList && cell.classList.contains('skeleton-loader')) return true;
            return Boolean(cell.querySelector && cell.querySelector('.skeleton-loader, [data-pending="true"]'));
        }

        function isUnfinishedTranslationText(cell, raw) {
            if (typeof window.isUnfinishedTranslationText !== 'function') {
                throw new Error('Required canonical isUnfinishedTranslationText helper is unavailable');
            }
            return window.isUnfinishedTranslationText(cell, raw);
        }

        function isTranslationColumnCell(td) {
            var col = td.getAttribute('data-col');
            if (col === getConfiguredTransColName() || col === 'WordDestination' || col === 'word_translation') return true;
            return Boolean(td.classList && td.classList.contains('col-translation'));
        }

        function findRowTranslationCell(tr) {
            if (!tr) return null;
            var tds = tr.getElementsByTagName('td');
            for (var i = 0; i < tds.length; i++) {
                if (isTranslationColumnCell(tds[i])) return tds[i];
            }
            return null;
        }

        function getTableRowTranslationToPlay(tr) {
            var cell = findRowTranslationCell(tr);
            if (isPendingTranslationCell(cell)) return "";
            var raw = (cell.textContent || cell.innerText || "").trim();
            if (isUnfinishedTranslationText(cell, raw)) return "";
            return sanitizeSpokenText(raw);
        }

        function bootstrapUiConfig() {
            var boot = window.AppState && window.AppState.bootstrap;
            return (boot && boot.ui_config) || {};
        }

        function effectiveAudioRmbSource() {
            var cfg = window.__CONFIG__ || {};
            var raw = cfg.audio_rmb_source || bootstrapUiConfig().audio_rmb_source || audioRmbSource;
            return String(raw || 'word_translation').trim().toLowerCase();
        }

        function toAudioBool(val) {
            if (typeof val !== 'string') return Boolean(val);
            var norm = val.trim().toLowerCase();
            return norm !== '' && norm !== 'false' && norm !== '0';
        }

        function isAudioRmbEnabled() {
            if (window.__CONFIG__ && window.__CONFIG__.audio_rmb_play !== undefined) {
                return toAudioBool(window.__CONFIG__.audio_rmb_play);
            }
            var uiCfg = bootstrapUiConfig();
            if (uiCfg.audio_rmb_play !== undefined) {
                return toAudioBool(uiCfg.audio_rmb_play);
            }
            return audioRmbPlay;
        }

        function resolveTableRowRmbAudio(row) {
            var mode = effectiveAudioRmbSource();
            if (mode === 'word_translation') {
                return { text: getTableRowTranslationToPlay(row), lang: getSessionTargetLang() };
            }
            return { text: getTableRowWordsToPlay(row, mode), lang: getSessionLang() };
        }

        /** @param {HTMLElement} tr @param {string} sourceMode */
        function getTableRowWordsToPlay(tr, sourceMode) {
            if (!tr) return "";
            if (sourceMode === 'word_translation') return getTableRowTranslationToPlay(tr);
            var tds = tr.getElementsByTagName('td');
            var lemma = "";
            var inflection = "";
            for (var m = 0; m < tds.length; m++) {
                var col = tds[m].getAttribute('data-col');
                if (col === getConfiguredLemmaColName() || col === 'WordSource') {
                    lemma = (tds[m].textContent || tds[m].innerText || "").trim();
                } else if (col === getConfiguredInflectedColName() || col === 'WordSourceInflectedForm') {
                    inflection = (tds[m].textContent || tds[m].innerText || "").trim();
                }
            }
            var textToPlay = (sourceMode === 'inflection' && inflection) ? inflection : lemma;
            if (!textToPlay) textToPlay = lemma || inflection;
            return sanitizeSpokenText(textToPlay);
        }

        /** @param {string} rawInflection @param {string} tokenText */
        function getCleanConstituentInflection(rawInflection, tokenText) {
            if (!rawInflection) return "";
            var parts = rawInflection.split(',');
            parts = parts.map(function(p) { return p.trim(); }).filter(function(p) { return p.length > 0; });
            if (parts.length <= 1) {
                return parts.length === 1 ? parts[0] : rawInflection.trim();
            }
            var cleanToken = (tokenText || "").trim().toLowerCase();
            var filtered = parts.filter(function(p) {
                return p.trim().toLowerCase() === cleanToken;
            });
            if (filtered.length > 0) {
                return filtered[0];
            }
            return parts[0];
        }

        // A contraction expands to multiple rows; omit its shared surface form
        // only in that explicit coordinate, never for a single inflected word.
        function getExpandedConstituentInflection(rawInflection, tokenText) {
            var token = tokenText.trim().toLowerCase();
            var variants = rawInflection.split(',').map(function (part) { return part.trim(); });
            var constituents = variants.filter(function (part) { return part && part.toLowerCase() !== token; });
            return constituents[0] || variants[0] || '';
        }

        /** @param {HTMLElement} span @param {string} sourceMode @param {HTMLElement[]} group */
        function getSpanSpecificSpokenWord(span, sourceMode, group) {
            if (!span) return "";
            var spanClean = (span.getAttribute('data-lower-clean') || span.getAttribute('data-original-text') || span.textContent || "").trim().toLowerCase();
            var spanText = (span.getAttribute('data-original-text') || span.textContent || span.innerText || "").trim();
            var tokenData = findTokenData(span);
            if (!tokenData || !tokenData.row_ids || tokenData.row_ids.length === 0) {
                return spanText;
            }

            var bestRowLemma = "";
            var bestRowInflected = "";
            var exactMatchFound = false;

            for (var j = 0; j < tokenData.row_ids.length; j++) {
                var rowId = tokenData.row_ids[j];
                var tr = findTableRowById(rowId);
                if (!tr) continue;

                var tds = tr.getElementsByTagName('td');
                var lemma = "";
                var inflected = "";
                for (var m = 0; m < tds.length; m++) {
                    var col = tds[m].getAttribute('data-col');
                    if (col === getConfiguredLemmaColName() || col === 'WordSource') {
                        lemma = (tds[m].textContent || tds[m].innerText || "").trim();
                    } else if (col === getConfiguredInflectedColName() || col === 'WordSourceInflectedForm') {
                        inflected = (tds[m].textContent || tds[m].innerText || "").trim();
                    }
                }

                var lemmaClean = lemma.toLowerCase();
                var inflectedClean = inflected.toLowerCase();
                var inflectedParts = inflectedClean.split(',').map(function(f) { return f.trim(); });

                if (lemmaClean === spanClean || inflectedClean === spanClean || inflectedParts.indexOf(spanClean) !== -1) {
                    bestRowLemma = lemma;
                    bestRowInflected = inflected;
                    exactMatchFound = true;
                    break;
                }

                if (!exactMatchFound && spanClean.length >= 4 && lemmaClean.length >= 4) {
                    var stemLen = Math.min(spanClean.length, lemmaClean.length, 5);
                    if (spanClean.substring(0, stemLen) === lemmaClean.substring(0, stemLen)) {
                        bestRowLemma = lemma;
                        bestRowInflected = inflected;
                        exactMatchFound = true;
                    }
                }

                if (!bestRowLemma && lemma) {
                    bestRowLemma = lemma;
                    bestRowInflected = inflected;
                }
            }

            if (sourceMode === 'inflection') {
                if (bestRowInflected) {
                    if (bestRowInflected.toLowerCase() !== spanClean && (bestRowInflected.indexOf('-') !== -1 || bestRowInflected.indexOf('_') !== -1 || bestRowInflected.indexOf(' ') !== -1 || bestRowInflected.indexOf('/') !== -1 || bestRowInflected.indexOf('\\\\') !== -1)) {
                        return spanText;
                    }
                    var cleanInf = getCleanConstituentInflection(bestRowInflected, spanClean);
                    if (cleanInf.toLowerCase() !== spanClean && !exactMatchFound) {
                        return spanText;
                    }
                    return cleanInf || bestRowLemma || spanText;
                }
                return spanText;
            } else {
                if (bestRowLemma.toLowerCase() !== spanClean && !exactMatchFound) {
                    return spanText;
                }
                if (bestRowLemma.toLowerCase() !== spanClean && (bestRowLemma.indexOf('-') !== -1 || bestRowLemma.indexOf('_') !== -1 || bestRowLemma.indexOf('/') !== -1 || bestRowLemma.indexOf('\\\\') !== -1 || bestRowLemma.indexOf(' ') !== -1)) {
                    return spanText;
                }
                return bestRowLemma || spanText;
            }
        }

        /** @param {HTMLElement} s @param {string} sourceMode @param {string=} chainMode */
        function getSingleTokenWordsToPlay(s, sourceMode, chainMode) {
            if (!s) return "";
             var words = [];
            var tokenData = findTokenData(s);
            var spanClean = (s.getAttribute('data-lower-clean') || s.getAttribute('data-original-text') || s.textContent || "").trim().toLowerCase();
            var spanText = (s.getAttribute('data-original-text') || s.textContent || s.innerText || "").trim();
            var isPurpleConstruct = s.classList && s.classList.contains('highlight-purple');

            if (!tokenData || !tokenData.row_ids || tokenData.row_ids.length === 0) {
                var sanitized = sanitizeSpokenText(spanText);
                if (sanitized) words.push(sanitized);
            } else if (isPurpleConstruct) {
                for (var j = 0; j < tokenData.row_ids.length; j++) {
                    var rowId = tokenData.row_ids[j];
                    var tr = findTableRowById(rowId);
                    if (!tr) continue;
                    var tds = tr.getElementsByTagName('td');
                    var lemma = "";
                    var inflected = "";
                    for (var m = 0; m < tds.length; m++) {
                        var col = tds[m].getAttribute('data-col');
                        if (col === getConfiguredLemmaColName() || col === 'WordSource') {
                            lemma = (tds[m].textContent || tds[m].innerText || "").trim();
                        } else if (col === getConfiguredInflectedColName() || col === 'WordSourceInflectedForm') {
                            inflected = (tds[m].textContent || tds[m].innerText || "").trim();
                        }
                    }
                    var term = (sourceMode === 'inflection' && inflected) ? inflected : lemma;
                    if (!term) term = lemma || inflected || spanText;
                    term = sanitizeSpokenText(term);
                    if (term && (words.length === 0 || words[words.length - 1] !== term)) {
                        words.push(term);
                    }
                }
            } else {
                // Check for direct-match rows (e.g. contractions like "isn't" -> [be, not], or sub-token "camel" -> [camel])
                var directMatchRows = [];
                for (var j = 0; j < tokenData.row_ids.length; j++) {
                    var rowId = tokenData.row_ids[j];
                    var tr = findTableRowById(rowId);
                    if (!tr) continue;

                    var tds = tr.getElementsByTagName('td');
                    var lemma = "";
                    var inflected = "";
                    for (var m = 0; m < tds.length; m++) {
                        var col = tds[m].getAttribute('data-col');
                        if (col === getConfiguredLemmaColName() || col === 'WordSource') {
                            lemma = (tds[m].textContent || tds[m].innerText || "").trim();
                        } else if (col === getConfiguredInflectedColName() || col === 'WordSourceInflectedForm') {
                            inflected = (tds[m].textContent || tds[m].innerText || "").trim();
                        }
                    }

                    var lemmaClean = lemma.toLowerCase();
                    var inflectedClean = inflected.toLowerCase();
                    var inflectedParts = inflectedClean.split(',').map(function(f) { return f.trim(); });

                    if (lemmaClean === spanClean || inflectedClean === spanClean || inflectedParts.indexOf(spanClean) !== -1) {
                        directMatchRows.push({ rowId: rowId, lemma: lemma, inflected: inflected });
                    }
                }

                if (directMatchRows.length > 1 && spanText) {
                    var exactCaseRows = directMatchRows.filter(function(r) {
                        var exactParts = String(r.inflected || "").split(',').map(function(f) { return f.trim(); });
                        return r.lemma === spanText || r.inflected === spanText || exactParts.indexOf(spanText) !== -1;
                    });
                    if (exactCaseRows.length > 0 && exactCaseRows.length < directMatchRows.length) {
                        directMatchRows = exactCaseRows;
                    }
                }

                if (directMatchRows.length > 0) {
                    for (var d = 0; d < directMatchRows.length; d++) {
                        var rowObj = directMatchRows[d];
                        if (sourceMode === 'inflection') {
                            var resolveInflection = directMatchRows.length > 1 ? getExpandedConstituentInflection : getCleanConstituentInflection;
                            var cleanInflection = resolveInflection(rowObj.inflected, spanClean);
                            if (cleanInflection && cleanInflection.toLowerCase() !== spanClean && (cleanInflection.indexOf('-') !== -1 || cleanInflection.indexOf('_') !== -1 || cleanInflection.indexOf(' ') !== -1 || cleanInflection.indexOf('/') !== -1 || cleanInflection.indexOf('\\\\') !== -1)) {
                                cleanInflection = (rowObj.lemma && rowObj.lemma.toLowerCase() === spanClean) ? rowObj.lemma : spanText;
                            }
                            var term = sanitizeSpokenText(cleanInflection || rowObj.lemma || spanText);
                            if (term && (words.length === 0 || words[words.length - 1] !== term)) {
                                words.push(term);
                            }
                        } else {
                            var term = sanitizeSpokenText(rowObj.lemma || spanText);
                            if (term && (words.length === 0 || words[words.length - 1] !== term)) {
                                words.push(term);
                            }
                        }
                    }
                } else {
                    var group = findCompoundSiblingSpans(s);
                    if ((!group || group.length <= 1) && tokenData.row_ids.length > 0) {
                        for (var j = 0; j < tokenData.row_ids.length; j++) {
                            var rowId = tokenData.row_ids[j];
                            var tr = findTableRowById(rowId);
                            if (!tr) continue;
                            var tds = tr.getElementsByTagName('td');
                            var lemma = "";
                            var inflected = "";
                            for (var m = 0; m < tds.length; m++) {
                                var col = tds[m].getAttribute('data-col');
                                if (col === getConfiguredLemmaColName() || col === 'WordSource') {
                                    lemma = (tds[m].textContent || tds[m].innerText || "").trim();
                                } else if (col === getConfiguredInflectedColName() || col === 'WordSourceInflectedForm') {
                                    inflected = (tds[m].textContent || tds[m].innerText || "").trim();
                                }
                            }
                            var term = (sourceMode === 'inflection' && inflected) ? inflected : lemma;
                            if (!term) term = lemma || inflected || spanText;
                            term = sanitizeSpokenText(term);
                            if (term && (words.length === 0 || words[words.length - 1] !== term)) {
                                words.push(term);
                            }
                        }
                    }
                    if (words.length === 0) {
                        var term = getSpanSpecificSpokenWord(s, sourceMode, [s]);
                        term = sanitizeSpokenText(term);
                        if (term) words.push(term);
                    }
                }
            }

            var delim = (chainMode === 'separate' || chainMode === 'per_word') ? ' ||| ' : ' ';
            return words.join(delim);
        }

        /** @param {HTMLElement} targetSpan @param {string} sourceMode */
        function getCompoundWordsToPlay(targetSpan, sourceMode) {
            if (!targetSpan) return "";
            var group = findCompoundSiblingSpans(targetSpan);
            if (!group || group.length === 0) group = [targetSpan];

             var words = [];
            for (var i = 0; i < group.length; i++) {
                var s = group[i];
                var term = getSingleTokenWordsToPlay(s, sourceMode);
                if (term) {
                    words.push(term);
                }
            }
            return words.join(' ');
        }

        /** @param {HTMLElement} span */
        function getWordLemma(span) {
            return getSingleTokenWordsToPlay(span, 'lemma');
        }

        /** @param {HTMLElement} span */
        function getWordInflectedForm(span) {
            return getSingleTokenWordsToPlay(span, 'inflection');
        }

        window.findTokenData = findTokenData;
        window.findTokenDataByVisualIdx = findTokenDataByVisualIdx;
        window.findTableRowById = findTableRowById;
        window.getRawRowTranslations = getRawRowTranslations;
        window.getWordTranslation = getWordTranslation;
        window.getWordLemma = getWordLemma;
        window.getWordInflectedForm = getWordInflectedForm;

        // Filtering can shorten the document below the current viewport mid-gesture.
        // Reserve only the visible extent, releasing it as the user scrolls back up.
        function reserveSelectionViewport() {
            if (window.AppState && window.AppState.filterSelectedOnly) {
                document.documentElement.style.minHeight = (window.pageYOffset + window.innerHeight) + 'px';
            }
        }

        function updateSelectionViewport() {
            if (document.documentElement.style.minHeight) reserveSelectionViewport();
        }

        if (window.__deskSelectionViewportScroll) {
            window.removeEventListener('scroll', window.__deskSelectionViewportScroll);
        }
        window.__deskSelectionViewportScroll = updateSelectionViewport;
        addEvent(window, 'scroll', updateSelectionViewport);

        /** @param {HTMLElement} span */
        function wireTokenSpan(span) {
            if (!span || span.__kw_token_instance === myDeskInstanceId) return;
            span.__kw_token_instance = myDeskInstanceId;
                addEvent(span, 'mousedown', function(e) {
                    if (window.__selectableTextMode) return;
                    if (window.__deskInstanceId && myDeskInstanceId !== window.__deskInstanceId) return;
                    e = (e || window.event);

                    if (e.button === 0) { // LMB
                        if (!workspaceCommandsReady()) return;
                        var clickedTokenData = findTokenData(span);
                        if (!clickedTokenData) return;
                        reserveSelectionViewport();
                        var lt = document.getElementById('lemma-table');
                        if (lt) {
                            lt.classList.add('kw-table-dragging');
                        }

                        var targetRowIds = (clickedTokenData.atomic_row_ids !== undefined && clickedTokenData.atomic_row_ids !== null)
                            ? clickedTokenData.atomic_row_ids.slice()
                            : ((clickedTokenData.row_ids && clickedTokenData.row_ids.slice) ? clickedTokenData.row_ids.slice() : []);

                        isTokenDragSelecting = true;
                        dragOccurred = false;
                        mousedownTargetSpan = span;

                        tokenDragStartIdx = -1;
                        tokenDragLastIdx = -1;
                        for (var k = 0; k < tokenSpans.length; k++) {
                            if (tokenSpans[k] === span) {
                                tokenDragStartIdx = k;
                                tokenDragLastIdx = k;
                                break;
                            }
                        }

                        var isVisuallyActive = (span.classList && (
                            span.classList.contains('highlight-orange-active') ||
                            span.classList.contains('highlight-purple-active') ||
                            span.classList.contains('active-subtoken')
                        ));
                        var isTokenPinned = (typeof isTokenPinnedInMVP === 'function') ? isTokenPinnedInMVP(span) : (span.classList && span.classList.contains('hl-mvp-pin'));
                        if (typeof findRelatedTokenSpans === 'function') {
                            var relSpans = findRelatedTokenSpans(span);
                            for (var r = 0; r < relSpans.length; r++) {
                                var rsp = relSpans[r];
                                if (rsp.classList) {
                                    if (rsp.classList.contains('highlight-orange-active') ||
                                        rsp.classList.contains('highlight-purple-active') ||
                                        rsp.classList.contains('active-subtoken')) {
                                        isVisuallyActive = true;
                                    }
                                    if (rsp.classList.contains('hl-mvp-pin')) {
                                        isTokenPinned = true;
                                    }
                                }
                            }
                        }

                        var isInActiveSelections = (clickedTokenData && isTokenInActiveSelections(Number(clickedTokenData.visual_idx)));
                        var visibleActive = getVisibleActiveTokenSelections();
                        var hasActiveTokens = visibleActive.length > 0;

                        var isRowSelected = false;
                        if (targetRowIds && targetRowIds.length > 0) {
                            for (var t = 0; t < targetRowIds.length; t++) {
                                var tidStr = String(targetRowIds[t]);
                                if (selectedRowIdsMap.hasOwnProperty(tidStr)) {
                                    isRowSelected = true;
                                    break;
                                }
                                for (var trIdx = 0; trIdx < tableRows.length; trIdx++) {
                                    var tr = tableRows[trIdx];
                                    if (String(tr.getAttribute('data-row-id')) === tidStr) {
                                        var pList = getExtraRowIds(tr);
                                        for (var p = 0; p < pList.length; p++) {
                                            if (selectedRowIdsMap.hasOwnProperty(pList[p])) {
                                                isRowSelected = true;
                                                break;
                                            }
                                        }
                                        break;
                                    }
                                }
                                if (isRowSelected) break;
                            }
                        }

                        var isRowBackedByActiveToken = false;
                        if (hasActiveTokens && targetRowIds && targetRowIds.length > 0) {
                            var targetMergedRowIds = {};
                            for (var t = 0; t < targetRowIds.length; t++) {
                                targetMergedRowIds[String(targetRowIds[t])] = true;
                            }
                            for (var trIdx = 0; trIdx < tableRows.length; trIdx++) {
                                var tr = tableRows[trIdx];
                                var pList = getRowGroupIds(tr);
                                var intersects = false;
                                for (var p = 0; p < pList.length; p++) {
                                    if (targetMergedRowIds[pList[p]]) {
                                        intersects = true;
                                        break;
                                    }
                                }
                                if (intersects) {
                                    for (var p = 0; p < pList.length; p++) {
                                        targetMergedRowIds[pList[p]] = true;
                                    }
                                }
                            }

                            for (var a = 0; a < visibleActive.length; a++) {
                                var activeItem = visibleActive[a];
                                var itemRowIds = activeItem.row_ids;
                                if (!itemRowIds) {
                                    var atd = (typeof findTokenDataByVisualIdx === 'function') ? findTokenDataByVisualIdx(Number(activeItem.visual_idx)) : null;
                                    if (atd) {
                                        itemRowIds = (atd.atomic_row_ids !== undefined) ? atd.atomic_row_ids : (atd.row_ids || []);
                                    } else if (activeItem.atomic_id !== null && activeItem.atomic_id !== undefined) {
                                        itemRowIds = [activeItem.atomic_id];
                                    }
                                }
                                if (itemRowIds && itemRowIds.length > 0) {
                                    for (var ir = 0; ir < itemRowIds.length; ir++) {
                                        if (targetMergedRowIds[String(itemRowIds[ir])]) {
                                            isRowBackedByActiveToken = true;
                                            break;
                                        }
                                    }
                                }
                                if (isRowBackedByActiveToken) break;
                            }
                        }

                        var isLemmaSelected = false;

                        rebuildOrphanWordIdxsMap();
                        var isOrphanSelected = false;
                        var wIdx = clickedTokenData ? clickedTokenData.visual_idx : null;
                        if (wIdx !== undefined && wIdx !== null && selectedOrphanWordIdxsMap.hasOwnProperty(String(wIdx))) {
                            isOrphanSelected = true;
                        }

                        var clickDecision = decideTokenClickAction({
                            hasActiveTokens: hasActiveTokens,
                            isVisuallyActive: isVisuallyActive,
                            isRowSelected: isRowSelected,
                            isRowBackedByActiveToken: isRowBackedByActiveToken,
                            isLemmaSelected: isLemmaSelected,
                            isInActiveSelections: isInActiveSelections,
                            isTokenPinned: isTokenPinned,
                            isOrphanSelected: isOrphanSelected
                        });
                        var isTableSelectedToken = clickDecision.isTableSelectedToken;
                        var shouldDeselect = clickDecision.shouldDeselect;

                        if (shouldDeselect) {
                            tokenDragMode = false;
                            if (typeof unpinTokenFromMVP === 'function') {
                                unpinTokenFromMVP(span);
                            }
                        } else {
                            tokenDragMode = true;
                            if (typeof pinTokenToMVP === 'function') {
                                pinTokenToMVP(span);
                            }
                        }

                        initialOrphanWordIdxsMap = Object.assign({}, selectedOrphanWordIdxsMap);
                        if (targetRowIds.length === 0) {
                            if (wIdx !== undefined && wIdx !== null) {
                                if (shouldDeselect) {
                                    delete selectedOrphanWordIdxsMap[String(wIdx)];
                                } else {
                                    selectedOrphanWordIdxsMap[String(wIdx)] = true;
                                }
                            }
                        }

                        initialSelectedMap = {};
                        for (var key in selectedRowIdsMap) {
                            if (selectedRowIdsMap.hasOwnProperty(key)) {
                                initialSelectedMap[key] = selectedRowIdsMap[key];
                            }
                        }
                        initialActiveTokenSelections = cloneActiveTokens(window.AppState && window.AppState.activeTokenSelections);

                        var relatedSpans = findRelatedTokenSpans(span);
                        var vIdxsToRemove = {};
                        for (var i = 0; i < relatedSpans.length; i++) {
                            var rSpan = relatedSpans[i];
                            var rTd = findTokenData(rSpan);
                            var rvIdx = rTd ? rTd.visual_idx : parseInt(String(rSpan.getAttribute('data-word-idx')), 10);
                            if (!isNaN(Number(rvIdx))) vIdxsToRemove[String(rvIdx)] = true;
                        }

                        var currentTableRows = (tableRows && tableRows.length > 0)
                            ? tableRows
                            :  (document.querySelectorAll('#lemma-table tbody tr[data-row-id], #lemma-table tr[data-row-id]'));
                        for (var j = 0; j < targetRowIds.length; j++) {
                            var tid = String(targetRowIds[j]);
                            if (tokenDragMode) {
                                selectedRowIdsMap[tid] = true;
                                for (var trIdx = 0; trIdx < currentTableRows.length; trIdx++) {
                                    var tr = currentTableRows[trIdx];
                                    var pList = getRowGroupIds(tr);
                                    if (pList.indexOf(tid) !== -1) {
                                        for (var p = 0; p < pList.length; p++) {
                                            selectedRowIdsMap[pList[p]] = true;
                                        }
                                    }
                                }
                            } else {
                                if (!isRowStillNeededByOtherActiveTokens(tid, vIdxsToRemove)) {
                                    delete selectedRowIdsMap[tid];
                                    for (var trIdx = 0; trIdx < currentTableRows.length; trIdx++) {
                                        var tr = currentTableRows[trIdx];
                                        var pList = getRowGroupIds(tr);
                                        if (pList.indexOf(tid) !== -1) {
                                            for (var p = 0; p < pList.length; p++) {
                                                delete selectedRowIdsMap[pList[p]];
                                            }
                                        }
                                    }
                                }
                            }
                        }
                        if (tokenDragMode) {
                            hasInteractiveFocus = true;
                            addTokenToActiveSelections(span);
                        } else {
                            removeTokenFromActiveSelections(span);
                            lastClickedRowId = null;
                            if (Object.keys(selectedRowIdsMap).length === 0 &&
                                Object.keys(selectedOrphanWordIdxsMap).length === 0 &&
                                getVisibleActiveTokenSelections().length === 0) {
                                hasInteractiveFocus = false;
                            }
                        }
                        syncSelectionsToCardsAndState();
                        updateRowStyles();
                        updateBidirectionalHighlights();
                        if (typeof refreshBookmarkClasses === 'function') {
                            refreshBookmarkClasses();
                        }

                        if (e.preventDefault) {
                            e.preventDefault();
                        } else {
                            e.returnValue = false;
                        }
                    } else if (e.button === 2) { // RMB
                        isRmbDragFlipping = true;
                        dragOccurred = false;
                        mousedownTargetSpan = span;

                        tokenDragStartIdx = -1;
                        tokenDragLastIdx = -1;
                        for (var k = 0; k < tokenSpans.length; k++) {
                            if (tokenSpans[k] === span) {
                                tokenDragStartIdx = k;
                                tokenDragLastIdx = k;
                                break;
                            }
                        }

                        rmbFlipMode = !span.classList.contains('flipped');
                        flipWord(span, rmbFlipMode);

                        initialFlippedMap = [];
                        for (var k = 0; k < tokenSpans.length; k++) {
                            initialFlippedMap.push(tokenSpans[k].classList.contains('flipped'));
                        }

                        if (e.preventDefault) {
                            e.preventDefault();
                        } else {
                            e.returnValue = false;
                        }
                    }
                });

                addEvent(span, 'mouseover', function(e) {
                    if (window.__selectableTextMode) return;
                    if (window.__deskInstanceId && myDeskInstanceId !== window.__deskInstanceId) return;
                    e = (e || window.event);
                    if (isTokenDragSelecting) {
                        if (e.buttons !== undefined && (e.buttons & 1) === 0) {
                            settleActiveTokenDrag(true);
                            updateRowStyles();
                            updateBidirectionalHighlights();
                            notifyAHKSelection();
                            return;
                        }
                        if (!dragOccurred) {
                            dragOccurred = true;
                            if (mousedownTargetSpan && tokenDragMode && typeof unpinTokenFromMVP === 'function') {
                                unpinTokenFromMVP(mousedownTargetSpan);
                            }
                        }

                        var currIdx = -1;
                        for (var k = 0; k < tokenSpans.length; k++) {
                            if (tokenSpans[k] === span) {
                                currIdx = k;
                                break;
                            }
                        }
                        if (currIdx === -1 || tokenDragStartIdx === -1) return;

                        selectedRowIdsMap = {};
                        for (var key in initialSelectedMap) {
                            if (initialSelectedMap.hasOwnProperty(key)) {
                                selectedRowIdsMap[key] = initialSelectedMap[key];
                            }
                        }
                        selectedOrphanWordIdxsMap = Object.assign({}, initialOrphanWordIdxsMap || {});
                        if (window.AppState && initialActiveTokenSelections !== null) {
                            window.AppState.activeTokenSelections = cloneActiveTokens(initialActiveTokenSelections);
                        }

                        var minIdx = Math.min(tokenDragStartIdx, currIdx);
                        var maxIdx = Math.max(tokenDragStartIdx, currIdx);

                        tokenDragLastIdx = currIdx;
                        for (var k = minIdx; k <= maxIdx; k++) {
                            var s = tokenSpans[k];
                            var td = findTokenData(s);
                            if (td) {
                                var atomics = (td.atomic_row_ids !== undefined)
                                    ? td.atomic_row_ids
                                    : (td.row_ids || []);
                                if (atomics.length === 0 && td.visual_idx !== undefined && td.visual_idx !== null) {
                                    if (tokenDragMode) {
                                        selectedOrphanWordIdxsMap[String(td.visual_idx)] = true;
                                    } else {
                                        delete selectedOrphanWordIdxsMap[String(td.visual_idx)];
                                    }
                                }
                                for (var j = 0; j < atomics.length; j++) {
                                    var aTid = String(atomics[j]);
                                    if (tokenDragMode) {
                                        selectedRowIdsMap[aTid] = true;
                                        for (var trIdx = 0; trIdx < tableRows.length; trIdx++) {
                                            var tr = tableRows[trIdx];
                                            var pList = getRowGroupIds(tr);
                                            if (pList.indexOf(aTid) !== -1) {
                                                for (var p = 0; p < pList.length; p++) {
                                                    selectedRowIdsMap[pList[p]] = true;
                                                }
                                            }
                                        }
                                    } else {
                                        delete selectedRowIdsMap[aTid];
                                    }
                                }
                            }
                            if (tokenDragMode) {
                                addTokenToActiveSelections(s);
                            } else {
                                removeTokenFromActiveSelections(s);
                            }
                        }

                        var evaluatedGroups = [];
                        for (var k = minIdx; k <= maxIdx; k++) {
                            var s = tokenSpans[k];
                            if (evaluatedGroups.indexOf(s) !== -1) continue;
                            var grp = findCompoundSiblingSpans(s);
                            for (var g = 0; g < grp.length; g++) {
                                evaluatedGroups.push(grp[g]);
                            }

                            var allInDragRange = true;
                            for (var g = 0; g < grp.length; g++) {
                                var grpSpan = grp[g];
                                var grpIdx = -1;
                                for (var idx = 0; idx < tokenSpans.length; idx++) {
                                    if (tokenSpans[idx] === grpSpan) {
                                        grpIdx = idx;
                                        break;
                                    }
                                }
                                if (grpIdx < minIdx || grpIdx > maxIdx) {
                                    allInDragRange = false;
                                    break;
                                }
                            }

                            if (allInDragRange) {
                                for (var g = 0; g < grp.length; g++) {
                                    var gTd = findTokenData(grp[g]);
                                    if (gTd && gTd.compound_row_ids) {
                                        for (var j = 0; j < gTd.compound_row_ids.length; j++) {
                                            var cRowId = String(gTd.compound_row_ids[j]);
                                            if (tokenDragMode) {
                                                selectedRowIdsMap[cRowId] = true;
                                            } else {
                                                delete selectedRowIdsMap[cRowId];
                                            }
                                        }
                                    }
                                }
                            }
                        }
                        syncSelectionsToCardsAndState();
                        updateRowStyles();
                        updateBidirectionalHighlights();
                    } else if (isRmbDragFlipping) {
                        if (e.isTrusted && e.buttons !== undefined && (e.buttons & 2) === 0) {
                            isRmbDragFlipping = false;
                            return;
                        }
                        var currIdx = -1;
                        for (var k = 0; k < tokenSpans.length; k++) {
                            if (tokenSpans[k] === span) {
                                currIdx = k;
                                break;
                            }
                        }
                        if (currIdx === -1 || tokenDragStartIdx === -1) return;
                        if (currIdx === tokenDragStartIdx && !dragOccurred) return;
                        dragOccurred = true;
                        tokenDragLastIdx = currIdx;

                        var minIdx = Math.min(tokenDragStartIdx, currIdx);
                        var maxIdx = Math.max(tokenDragStartIdx, currIdx);

                        for (var k = 0; k < tokenSpans.length; k++) {
                            var s = tokenSpans[k];
                            var inRange = (k >= minIdx && k <= maxIdx);
                            var shouldFlip = inRange ? rmbFlipMode : (initialFlippedMap && initialFlippedMap[k]);
                            flipWord(s, !!shouldFlip, false);
                        }
                    }
                });
        }

        function rebindTokenSpans() {
            if (!isActiveDeskInstance()) return;
            var sc = document.getElementById('source-container');
            var spans = sc ? sc.getElementsByTagName('span') : [];
            tokenSpans = [];
            for (var i = 0; i < spans.length; i++) {
                var sp = spans[i];
                if (sp.classList.contains('word')) {
                    tokenSpans.push(sp);
                    wireTokenSpan(sp);
                }
            }
        }
        window.rebindTokenSpans = rebindTokenSpans;
        rebindTokenSpans();

        sourceContainer = document.getElementById('source-container');
        if (sourceContainer) {
            addEvent(sourceContainer, 'contextmenu', /** @param {MouseEvent} e */ function(e) {
                if (window.__selectableTextMode) return;
                e = (e || window.event);
                if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                return false;
            });
        }

        lemmaTable = document.getElementById('lemma-table');
        tableRows = [];
    function detectHasHighlightCol() {
        if (window.__CONFIG__ && window.__CONFIG__.has_highlight_col !== undefined) {
            return !!(window.__CONFIG__.has_highlight_col === true || window.__CONFIG__.has_highlight_col === 'true');
        }
        var w = window;
        if (w.AppState && w.AppState.bootstrap) {
            var b = w.AppState.bootstrap;
            if (b.ui_config && b.ui_config.has_highlight_col !== undefined) {
                return !!b.ui_config.has_highlight_col;
            }
            if (b.headers && Array.isArray(b.headers)) {
                for (var i = 0; i < b.headers.length; i++) {
                    var h = String(b.headers[i]).toLowerCase();
                    if (h === 'deskselected' || h === 'selected' || h === 'highlight') return true;
                }
            }
        }
        var bEl = document.getElementById('kardenwort-bootstrap');
        var rawBootstrap = bEl ? String(bEl.textContent || '').trim() : '';
        if (rawBootstrap && rawBootstrap !== '{}') {
            try {
                var bData = JSON.parse(rawBootstrap);
                if (bData.ui_config && bData.ui_config.has_highlight_col !== undefined) {
                    return !!bData.ui_config.has_highlight_col;
                }
                if (bData.headers && Array.isArray(bData.headers)) {
                    for (var k = 0; k < bData.headers.length; k++) {
                        var hk = String(bData.headers[k]).toLowerCase();
                        if (hk === 'deskselected' || hk === 'selected' || hk === 'highlight') return true;
                    }
                }
            } catch(e) { console.error("[Init] Malformed #kardenwort-bootstrap JSON:", e); }
        }
        var sessEl = document.getElementById('session-data');
        var rawSess = sessEl ? String(sessEl.textContent || '').trim() : '';
        if (rawSess && rawSess !== '{}') {
            try {
                var sData = JSON.parse(rawSess);
                if (sData.headers && Array.isArray(sData.headers)) {
                    for (var j = 0; j < sData.headers.length; j++) {
                        var hj = String(sData.headers[j]).toLowerCase();
                        if (hj === 'deskselected' || hj === 'selected' || hj === 'highlight') return true;
                    }
                }
            } catch(e) { console.error("[Init] Malformed #session-data JSON:", e); }
        }
        return false;
    }
    hasHighlightCol = detectHasHighlightCol();

    /** @param {HTMLElement} row */
    function wireTableRowEvents(row) {
        addEvent(row, 'mousedown', function(e) {
            if (window.__selectableTextMode) return;
            if (!isActiveDeskInstance()) return;
            e = (e || window.event);
            var target = (e.target || e.srcElement);
            if (target && target.tagName === 'INPUT') {
                return;
            }
            if (e.button === 0 && isLookupOccurrenceEdit(row, target)) return;
            if (e.button !== 0 && e.button !== 2) {
                return;
            }
            if (e.button === 0) {
                if (!workspaceCommandsReady()) return;
                if (clearActiveCardTokenSelections() && typeof saveActiveTokenFocus === 'function') {
                    saveActiveTokenFocus();
                }
            }
            var rowIdStr = String(row.getAttribute('data-row-id'));
            var rowId = parseInt(String(rowIdStr), 10);
            var constituentIds = getRowGroupIds(row);

            var rowVisualIdx = -1;
            for (var rIdx = 0; rIdx < tableRows.length; rIdx++) {
                if (tableRows[rIdx] === row) {
                    rowVisualIdx = rIdx;
                    break;
                }
            }

            var lt = document.getElementById('lemma-table');
            var isFilterActive = lt && lt.classList.contains('kw-filter-selected-only');

            if (e.button === 0) { // LMB
                if (lt) {
                    lt.classList.add('kw-table-dragging');
                }
                isDragSelecting = true;
                dragOccurred = false;
                dragStartX = (e && e.clientX !== undefined) ? e.clientX : 0;
                dragStartY = (e && e.clientY !== undefined) ? e.clientY : 0;
                mousedownTargetRow = row;
                isShiftClick = !!(e.shiftKey && (lastClickedVisualIdx !== -1 || lastClickedRowId !== null));
                isCtrlKey = !!(e.ctrlKey || e.metaKey);

                if (isShiftClick) {
                    var sVisualIdx = (lastClickedVisualIdx !== -1) ? lastClickedVisualIdx : rowVisualIdx;
                    dragStartVisualIdx = sVisualIdx;
                    dragLastVisualIdx = rowVisualIdx;
                    dragStartRowId = lastClickedRowId;
                    dragLastRowId = rowId;
                    dragSelectMode = true;

                    initialSelectedMap = {};
                    for (var key in selectedRowIdsMap) {
                        if (selectedRowIdsMap.hasOwnProperty(key)) {
                            initialSelectedMap[key] = selectedRowIdsMap[key];
                        }
                    }

                    var start = Math.min(sVisualIdx, rowVisualIdx);
                    var end = Math.max(sVisualIdx, rowVisualIdx);
                    for (var rIdx = start; rIdx <= end; rIdx++) {
                        if (rIdx >= 0 && rIdx < tableRows.length) {
                            var tr = tableRows[rIdx];
                            var pIds = getRowGroupIds(tr);
                            for (var p = 0; p < pIds.length; p++) {
                                selectedRowIdsMap[pIds[p]] = true;
                            }
                        }
                    }
                    syncSelectionsToCardsAndState();
                } else {
                    dragStartVisualIdx = rowVisualIdx;
                    dragLastVisualIdx = rowVisualIdx;
                    dragStartRowId = rowId;
                    dragLastRowId = rowId;
                    var isCurrentlySelected = selectedRowIdsMap.hasOwnProperty(rowIdStr) ||
                        constituentIds.some(function(cid) { return selectedRowIdsMap.hasOwnProperty(cid); });
                    dragSelectMode = !isCurrentlySelected;

                    initialSelectedMap = {};
                    for (var key in selectedRowIdsMap) {
                        if (selectedRowIdsMap.hasOwnProperty(key)) {
                            initialSelectedMap[key] = selectedRowIdsMap[key];
                        }
                    }

                    for (var cIdx = 0; cIdx < constituentIds.length; cIdx++) {
                        var cId = constituentIds[cIdx];
                        if (dragSelectMode) {
                            selectedRowIdsMap[cId] = true;
                        } else {
                            delete selectedRowIdsMap[cId];
                        }
                    }
                    if (!dragSelectMode) {
                        pruneActiveTokensByRowOrLemma(rowIdStr);
                        for (var cIdx = 0; cIdx < constituentIds.length; cIdx++) {
                            pruneActiveTokensByRowOrLemma(constituentIds[cIdx]);
                        }
                    }
                    syncSelectionsToCardsAndState();
                }

                lastClickedVisualIdx = rowVisualIdx;
                var nextRowFocus = resolveInteractiveRowFocus(rowId, dragSelectMode);
                lastClickedRowId = nextRowFocus;
                focusedRowId = nextRowFocus;
                hasInteractiveFocus = nextRowFocus !== null;
                updateRowStyles();
                updateBidirectionalHighlights();
                notifyAHKSelection();
            } else if (e.button === 2) { // RMB
                if (isAudioRmbEnabled()) {
                    var rmbAudio = resolveTableRowRmbAudio(row);
                    if (rmbAudio.text && rmbAudio.lang) {
                        playAudio(rmbAudio.text, rmbAudio.lang);
                    }
                }
            }

            e = (e || window.event);
            if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
            return false;
        });

        addEvent(row, 'mouseover', function(e) {
            if (window.__selectableTextMode) return;
            if (!isActiveDeskInstance()) return;
            e = (e || window.event);
            var lt = document.getElementById('lemma-table');
            var isFilterActive = lt && lt.classList.contains('kw-filter-selected-only');

            if (isDragSelecting) {
                if (e.buttons !== undefined && (e.buttons & 1) === 0) {
                    if (lt) {
                        lt.classList.remove('kw-table-dragging');
                    }
                    isDragSelecting = false;
                    dragStartVisualIdx = -1;
                    dragLastVisualIdx = -1;
                    updateRowStyles();
                    notifyAHKSelection();
                    return;
                }
                if (!dragOccurred) {
                    var curX = (e && e.clientX !== undefined) ? e.clientX : 0;
                    var curY = (e && e.clientY !== undefined) ? e.clientY : 0;
                    var hasCoords = (dragStartX !== 0 || dragStartY !== 0 || curX !== 0 || curY !== 0);
                    if (hasCoords) {
                        var dx = curX - dragStartX;
                        var dy = curY - dragStartY;
                        if (Math.sqrt(dx * dx + dy * dy) < 5) {
                            return;
                        }
                    } else if (row === mousedownTargetRow) {
                        return;
                    }
                    dragOccurred = true;
                }
                var rowId = parseInt(String(row.getAttribute('data-row-id')), 10);
                dragLastRowId = rowId;

                var currentVisualIdx = -1;
                for (var rIdx = 0; rIdx < tableRows.length; rIdx++) {
                    if (tableRows[rIdx] === row) {
                        currentVisualIdx = rIdx;
                        break;
                    }
                }
                if (currentVisualIdx !== -1) {
                    dragLastVisualIdx = currentVisualIdx;
                }

                // Reset to the state before the current drag gesture started
                selectedRowIdsMap = {};
                for (var key in initialSelectedMap) {
                    if (initialSelectedMap.hasOwnProperty(key)) {
                        selectedRowIdsMap[key] = initialSelectedMap[key];
                    }
                }

                // Apply the visual drag selection range from dragStartVisualIdx to currentVisualIdx
                var sIdx = (dragStartVisualIdx !== -1) ? dragStartVisualIdx : currentVisualIdx;
                var eIdx = (currentVisualIdx !== -1) ? currentVisualIdx : sIdx;
                var start = Math.min(sIdx, eIdx);
                var end = Math.max(sIdx, eIdx);

                for (var rIdx = start; rIdx <= end; rIdx++) {
                    if (rIdx >= 0 && rIdx < tableRows.length) {
                        var tr = tableRows[rIdx];
                        if (isFilterActive && tr.getAttribute('data-filter-hidden') === '1') {
                            continue;
                        }
                        var pIds = getRowGroupIds(tr);
                        for (var p = 0; p < pIds.length; p++) {
                            if (dragSelectMode) {
                                selectedRowIdsMap[pIds[p]] = true;
                            } else {
                                delete selectedRowIdsMap[pIds[p]];
                            }
                        }
                    }
                }
                syncSelectionsToCardsAndState();
                focusedRowId = rowId;
                updateRowStyles();
                updateBidirectionalHighlights();
            }
        });

        var tds = row.getElementsByTagName('td');
        for (var j = 0; j < tds.length; j++) {
            if (tds[j].classList.contains('editable')) {
                (function(cell) {
                    addEvent(cell, 'click', function(e) {
                        if (window.__selectableTextMode) return;
                        if (!isActiveDeskInstance()) return;
                        lastClickedCell = cell;
                    });
                    addEvent(cell, 'mouseover', function(e) {
                        if (window.__selectableTextMode) return;
                        if (!isActiveDeskInstance()) return;
                        lastHoveredCell = cell;
                    });
                    addEvent(cell, 'mouseout', function(e) {
                        if (window.__selectableTextMode) return;
                        if (!isActiveDeskInstance()) return;
                        if (lastHoveredCell === cell) {
                            lastHoveredCell = null;
                        }
                    });
                    addEvent(cell, 'dblclick', function() {
                        if (window.__selectableTextMode) return;
                        if (!isActiveDeskInstance()) return;
                        makeEditable(cell);
                    });
                })(tds[j]);
            }
        }
    }

    function acceptRenderedSelection(rows, selectedIds) {
        if (!selectedIds) return;
        var ids = selectedIds.map(String);
        rows.forEach(function(row) {
            var pIds = getRowGroupIds(row);
            var isMatched = pIds.some(function(id) { return ids.indexOf(id) !== -1; });
            if (isMatched) {
                pIds.forEach(function(id) { selectedRowIdsMap[id] = true; });
            }
        });
    }

    function rebindTableRows(selectedIds) {
        if (!isActiveDeskInstance()) return;
        var hasCardsElement = !!document.getElementById('sentence-cards');
        var isContainerMode = !!(document.getElementById('delivery-mode') && (requireElement('delivery-mode').textContent || '').trim() === 'container');
        var cardsList = (hasCardsElement || isContainerMode) && (window.WorkspaceTabs && typeof window.WorkspaceTabs.getCards === 'function')
            ? window.WorkspaceTabs.getCards()
            : null;
        if (!cardsList && (hasCardsElement || isContainerMode)) {
            var cardsScript = document.getElementById('sentence-cards');
            if (cardsScript && cardsScript.textContent) {
                try { cardsList = JSON.parse(cardsScript.textContent); } catch (e) { console.error('[Bootstrap] Failed to parse #sentence-cards JSON:', e); throw e; }
            }
        }
        selectedRowIdsMap = {};
        var sharedState = window.AppStore.getState();
        sharedState.selectedOccurrences = sharedState.selectedOccurrences || {};
        sharedState.overviewSelections = sharedState.overviewSelections || {};
        if (typeof restoreActiveTokenFocus === 'function') restoreActiveTokenFocus();
        var lt = document.getElementById('lemma-table');
        tableRows = [];
        if (lt) {
            var tbodies = lt.getElementsByTagName('tbody');
            var rowsContainer = tbodies.length > 0 ? tbodies[0] : lt;
            var allRows = rowsContainer.getElementsByTagName('tr');
            for (var i = 0; i < allRows.length; i++) {
                if (allRows[i].getAttribute('data-row-id') !== null) {
                    tableRows.push(allRows[i]);
                }
            }
        }
        acceptRenderedSelection(tableRows, selectedIds);
        for (var i = 0; i < tableRows.length; i++) {
            var r = tableRows[i];
            if (!r.getAttribute('data-testid')) r.setAttribute('data-testid', 'kw-lemma-row');
            var rIdStr = String(r.getAttribute('data-row-id'));
            var isHl = (r.getAttribute('data-selected') === '1' || r.classList.contains('selected') || r.classList.contains('kw-row-selected'));
            if (!initialHighlights.hasOwnProperty(rIdStr)) {
                initialHighlights[rIdStr] = isHl;
            }
            if (isHl) {
                var pIds = getRowGroupIds(r);
                for (var p = 0; p < pIds.length; p++) {
                    selectedRowIdsMap[pIds[p]] = true;
                }
            }
            if (r.__kw_wired !== myDeskInstanceId) {
                r.__kw_wired = myDeskInstanceId;
                wireTableRowEvents(r);
            }
        }
        syncSelectionsToCardsAndState();
        updateRowStyles();
        updateBidirectionalHighlights();
        if (typeof refreshBookmarkClasses === 'function') {
            refreshBookmarkClasses();
        }
    }
    window.rebindTableRows = rebindTableRows;
    rebindTableRows();

    /** @param {MouseEvent} e */
    function handleMouseUp(e) {
            if (window.__deskInstanceId && myDeskInstanceId !== window.__deskInstanceId) return;
            e = (e || window.event);
            if (isTokenDragSelecting) reserveSelectionViewport();
            var lt = document.getElementById('lemma-table');
            if (lt) {
                lt.classList.remove('kw-table-dragging');
            }
            var isMouseUpCtrl = !!(e && (e.ctrlKey || e.metaKey));
            var activeCtrl = isCtrlKey || isMouseUpCtrl;
            var needNotify = false;
            if (isDragSelecting || isTokenDragSelecting || isRmbDragFlipping) {
                if (dragOccurred) {
                    justFinishedDrag = true;
                    window.__deskJustFinishedDrag = true;
                    setTimeout(function() {
                        justFinishedDrag = false;
                        window.__deskJustFinishedDrag = false;
                    }, 50);
                }

                if (isDragSelecting && audioLmbPlay) {
                    if (dragSelectMode) {
                        var sourceLang = getSessionLang();
                        if (!dragOccurred && !isShiftClick) {
                            var targetRow = mousedownTargetRow;
                            if (targetRow) {
                                var rowIdStr = String(targetRow.getAttribute('data-row-id'));
                                if (selectedRowIdsMap[rowIdStr]) {
                                    var singleText = getTableRowWordsToPlay(targetRow, audioLmbSource);
                                    if (singleText) {
                                        playAudio(singleText, sourceLang);
                                    }
                                }
                            }
                        } else {
                            if (audioTableRangeMode === 'all' || activeCtrl) {
                                var sIdx = (dragStartVisualIdx !== -1 && dragStartVisualIdx !== null) ? dragStartVisualIdx : 0;
                                var eIdx = (dragLastVisualIdx !== -1 && dragLastVisualIdx !== null) ? dragLastVisualIdx : sIdx;
                                var minRow = Math.min(sIdx, eIdx);
                                var maxRow = Math.max(sIdx, eIdx);
                                var rowWords = [];
                                for (var r = minRow; r <= maxRow; r++) {
                                    if (r >= 0 && r < tableRows.length) {
                                        var tr = tableRows[r];
                                        var pIds = getRowGroupIds(tr);
                                        var isSel = pIds.some(function(cid) { return selectedRowIdsMap.hasOwnProperty(cid); });
                                        if (isSel) {
                                            var term = getTableRowWordsToPlay(tr, audioLmbSource);
                                            if (term) {
                                                rowWords.push(term);
                                            }
                                        }
                                    }
                                }
                                if (rowWords.length > 0) {
                                    if (audioLmbChainMode === 'separate' || audioLmbChainMode === 'per_word') {
                                        playAudio(rowWords.join(' ||| '), sourceLang);
                                    } else {
                                        var joinedText = rowWords.join(' ');
                                        if (joinedText) {
                                            playAudio(joinedText, sourceLang);
                                        }
                                    }
                                }
                            }
                        }
                    }
                } else if (isTokenDragSelecting && tokenDragMode && audioLmbPlay && tokenDragStartIdx !== -1) {
                    var minIdx = (tokenDragLastIdx !== -1) ? Math.min(tokenDragStartIdx, tokenDragLastIdx) : tokenDragStartIdx;
                    var maxIdx = (tokenDragLastIdx !== -1) ? Math.max(tokenDragStartIdx, tokenDragLastIdx) : tokenDragStartIdx;
                    if (dragOccurred && minIdx !== maxIdx) {
                        var shouldPlay = (audioSourceRangeMode === 'all' || activeCtrl);
                        if (shouldPlay) {
                            var dragWords = [];
                            for (var k = minIdx; k <= maxIdx; k++) {
                                var term = getSingleTokenWordsToPlay(tokenSpans[k], audioLmbSource, audioLmbChainMode);
                                if (term) {
                                    dragWords.push(term);
                                }
                            }
                            if (dragWords.length > 0) {
                                var sourceLang = getSessionLang();
                                if (audioLmbChainMode === 'separate' || audioLmbChainMode === 'per_word') {
                                    playAudio(dragWords.join(' ||| '), sourceLang);
                                } else {
                                    var dragText = dragWords.join(' ');
                                    if (dragText) {
                                        playAudio(dragText, sourceLang);
                                    }
                                }
                            }
                        }
                    } else {
                        var targetSpan = mousedownTargetSpan || (tokenDragStartIdx !== -1 ? tokenSpans[tokenDragStartIdx] : null);
                        if (targetSpan) {
                            var singleText = getSingleTokenWordsToPlay(targetSpan, audioLmbSource, audioLmbChainMode);
                            if (singleText) {
                                var sourceLang = getSessionLang();
                                playAudio(singleText, sourceLang);
                            }
                        }
                    }
                } else if (isRmbDragFlipping && rmbFlipMode && isAudioRmbEnabled() && tokenDragStartIdx !== -1) {
                    var minIdx = (tokenDragLastIdx !== -1) ? Math.min(tokenDragStartIdx, tokenDragLastIdx) : tokenDragStartIdx;
                    var maxIdx = (tokenDragLastIdx !== -1) ? Math.max(tokenDragStartIdx, tokenDragLastIdx) : tokenDragStartIdx;
                    var targetLang = getSessionTargetLang();

                    if (dragOccurred && minIdx !== maxIdx) {
                        var dragTranslations = [];
                        for (var k = minIdx; k <= maxIdx; k++) {
                            var s = tokenSpans[k];
                            var grp = findCompoundSiblingSpans(s);
                            var rawTrans = (grp && grp.length > 1)
                                ? [getSpanSpecificTranslation(s, grp)]
                                : getRawRowTranslations(s);
                            if (!rawTrans || rawTrans.length === 0) {
                                var wt = getWordTranslation(s);
                                if (wt) rawTrans = [wt];
                            }
                            var delim = (audioRmbChainMode === 'separate' || audioRmbChainMode === 'per_word') ? ' ||| ' : ' ';
                            var cleanParts = [];
                            for (var t = 0; t < rawTrans.length; t++) {
                                var c = sanitizeSpokenText(rawTrans[t]);
                                if (c) cleanParts.push(c);
                            }
                            if (cleanParts.length > 0) {
                                dragTranslations.push(cleanParts.join(delim));
                            }
                        }
                        if (dragTranslations.length > 0) {
                            if (audioRmbChainMode === 'separate' || audioRmbChainMode === 'per_word') {
                                playAudio(dragTranslations.join(' ||| '), targetLang);
                            } else {
                                var dragText = dragTranslations.join(' ');
                                if (dragText) {
                                    playAudio(dragText, targetLang);
                                }
                            }
                        }
                    } else {
                        var targetSpan = mousedownTargetSpan || (tokenDragStartIdx !== -1 ? tokenSpans[tokenDragStartIdx] : null);
                        if (targetSpan) {
                            var grp = findCompoundSiblingSpans(targetSpan);
                            var rawTrans = (grp && grp.length > 1)
                                ? [getSpanSpecificTranslation(targetSpan, grp)]
                                : getRawRowTranslations(targetSpan);
                            if (!rawTrans || rawTrans.length === 0) {
                                var wt = getWordTranslation(targetSpan);
                                if (wt) rawTrans = [wt];
                            }
                            var delim = (audioRmbChainMode === 'separate' || audioRmbChainMode === 'per_word') ? ' ||| ' : ' ';
                            var cleanParts = [];
                            for (var t = 0; t < rawTrans.length; t++) {
                                var c = sanitizeSpokenText(rawTrans[t]);
                                if (c) cleanParts.push(c);
                            }
                            if (cleanParts.length > 0) {
                                playAudio(cleanParts.join(delim), targetLang);
                            }
                        }
                    }
                }

                var shouldSaveTokenDrag = isTokenDragSelecting &&
                    activeTokensSignature(initialActiveTokenSelections) !== activeTokensSignature(window.AppState && window.AppState.activeTokenSelections);
                isDragSelecting = false;
                isTokenDragSelecting = false;
                initialActiveTokenSelections = null;
                initialOrphanWordIdxsMap = null;
                isRmbDragFlipping = false;
                updateRowStyles();
                updateBidirectionalHighlights();
                if (shouldSaveTokenDrag) {
                    saveActiveTokenFocus();
                }
                needNotify = true;
            }
            mousedownTargetSpan = null;
            mousedownTargetRow = null;
            dragStartX = 0;
            dragStartY = 0;
            dragStartRowId = null;
            dragLastRowId = null;
            dragStartVisualIdx = -1;
            dragLastVisualIdx = -1;
            isShiftClick = false;
            isCtrlKey = false;
            tokenDragStartIdx = -1;
            tokenDragLastIdx = -1;
            if (needNotify) {
                notifyAHKSelection();
            }
        }
        function settleCancelledDrag() {
            if (window.__deskInstanceId && myDeskInstanceId !== window.__deskInstanceId) return;
            var lt = document.getElementById('lemma-table');
            if (lt) lt.classList.remove('kw-table-dragging');
            var hadDrag = isDragSelecting || isTokenDragSelecting || isRmbDragFlipping;
            if (!hadDrag) return;
            var settledToken = settleActiveTokenDrag(true);
            isDragSelecting = false;
            isTokenDragSelecting = false;
            isRmbDragFlipping = false;
            initialActiveTokenSelections = null;
            initialOrphanWordIdxsMap = null;
            mousedownTargetSpan = null;
            mousedownTargetRow = null;
            dragStartX = 0;
            dragStartY = 0;
            dragStartRowId = null;
            dragLastRowId = null;
            dragStartVisualIdx = -1;
            dragLastVisualIdx = -1;
            isShiftClick = false;
            isCtrlKey = false;
            tokenDragStartIdx = -1;
            tokenDragLastIdx = -1;
            dragOccurred = false;
            updateRowStyles();
            updateBidirectionalHighlights();
            if (settledToken || hadDrag) {
                notifyAHKSelection();
            }
        }

        if (window.__deskHandleMouseUp) {
            if (document.removeEventListener) {
                document.removeEventListener('mouseup', window.__deskHandleMouseUp);
                window.removeEventListener('mouseup', window.__deskHandleMouseUp);
            }
        }
        if (window.__deskSettleCancelledDrag) {
            if (document.removeEventListener) {
                window.removeEventListener('blur', window.__deskSettleCancelledDrag);
                document.removeEventListener('pointercancel', window.__deskSettleCancelledDrag);
            }
        }
        window.__deskHandleMouseUp = handleMouseUp;
        window.__deskSettleCancelledDrag = settleCancelledDrag;
        addEvent(document, 'mouseup', handleMouseUp);
        addEvent(window, 'mouseup', handleMouseUp);
        addEvent(window, 'blur', settleCancelledDrag);
        addEvent(document, 'pointercancel', settleCancelledDrag);

        addEvent(document, 'contextmenu', /** @param {MouseEvent} e */ function(e) {
            if (window.__selectableTextMode) return;
            if (justFinishedDrag) {
                e = (e || window.event);
                if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                return false;
            }
        });

        function isLangModalOpen() {
            var langModal = document.getElementById('kw-lang-modal');
            return Boolean(langModal && langModal.style.display !== 'none' && !langModal.classList.contains('hidden'));
        }

        addEvent(document, 'keydown', function(e) {
            e = (e || window.event);
            var keyCode = e.keyCode || e.which;
            var isSaveKey = (keyCode === 83 || (e.key && (e.key.toLowerCase() === 's' || e.key.toLowerCase() === 'ы')) || e.code === 'KeyS');
            if ((e.ctrlKey || e.metaKey) && isSaveKey) { // Ctrl+S
                if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                var saveBtn = (document.getElementById('kw-btn-save'));
                if (saveBtn && !saveBtn.disabled) {
                    saveBtn.click();
                } else if (typeof window.onSaveClick === 'function') {
                    window.onSaveClick();
                }
                return false;
            }

            if (keyCode === 116 || e.key === 'F5') { // F5 -> update
                if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                var updateBtn = (document.getElementById('kw-btn-update'));
                if (updateBtn && !updateBtn.disabled) {
                    updateBtn.click();
                } else if (typeof window.onUpdateClick === 'function') {
                    window.onUpdateClick();
                }
                return false;
            }

            var activeEl = document.activeElement;
            if (activeEl && (activeEl.tagName === 'INPUT' || activeEl.tagName === 'TEXTAREA')) return;

            if ((e.ctrlKey || e.metaKey) && (keyCode === 65 || e.key === 'a' || e.key === 'A')) { // Ctrl+A or Ctrl+Shift+A
                if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                if (e.shiftKey) {
                    if (typeof window.onHandToolClick === 'function') window.onHandToolClick();
                    return false;
                }
                if (typeof window.selectAllRows === 'function') {
                    window.selectAllRows();
                    return;
                }
                if (typeof tableRows !== 'undefined' && tableRows.length > 0) {
                    for (var i = 0; i < tableRows.length; i++) {
                        var rowId = String(tableRows[i].getAttribute('data-row-id'));
                        selectedRowIdsMap[rowId] = true;
                        if (!window.WorkspaceTabs || !window.WorkspaceTabs.getCards) {
                            var extra = getExtraRowIds(tableRows[i]);
                            for (var p = 0; p < extra.length; p++) {
                                selectedRowIdsMap[extra[p]] = true;
                            }
                        }
                    }
                    hasInteractiveFocus = true;
                    updateRowStyles();
                    updateBidirectionalHighlights();
                    if (typeof notifyAHKSelection !== 'undefined') {
                        notifyAHKSelection();
                    }
                }
                return;
            }
            if (keyCode === 27) { // Escape key
                if (isLangModalOpen()) return;
                try {
                    if (window.getSelection) {
                        var sel = window.getSelection();
                        if (sel && sel.removeAllRanges) {
                            sel.removeAllRanges();
                        }
                    } else if (document.selection && document.selection.empty) {
                        document.selection.empty();
                    }
                } catch(e) {
                    // Non-fatal: browser selection clearing can throw in detached/embedded WebView ranges.
                    console.debug("[Selection] Browser selection clear skipped:", e);
                }
                if (window.clearMVPBookmarks) {
                    var bCleared = window.clearMVPBookmarks();
                    if (bCleared) {
                        if (settleActiveTokenDrag(true)) {
                            updateRowStyles();
                            updateBidirectionalHighlights();
                            notifyAHKSelection();
                        }
                        return;
                    }
                }
                clearAllSelections();
                lastClickedVisualIdx = -1;
                lastClickedRowId = null;
                focusedRowId = null;
                updateRowFocus(false);
                updateBidirectionalHighlights();
                notifyAHKSelection();
                return;
            }
            if (keyCode === 40 || keyCode === 38) { // ArrowDown or ArrowUp
                if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                if (tableRows.length === 0) return;

                var visibleRows = [];
                var lt = document.getElementById('lemma-table');
                var isFilterActive = lt && lt.classList.contains('kw-filter-selected-only');
                for (var vr = 0; vr < tableRows.length; vr++) {
                    var rEl = tableRows[vr];
                    var isHidden = false;
                    if (isFilterActive && rEl.getAttribute('data-selected') === '0') {
                        isHidden = true;
                    } else if (rEl.style.display === 'none') {
                        isHidden = true;
                    } else if (rEl.offsetParent === null) {
                        isHidden = true;
                    }
                    if (!isHidden) {
                        visibleRows.push(rEl);
                    }
                }
                if (visibleRows.length === 0) return;

                var currentVisIdx = -1;
                for (var v = 0; v < visibleRows.length; v++) {
                    var vRowId = parseInt(String(visibleRows[v].getAttribute('data-row-id')), 10);
                    if (vRowId === focusedRowId) {
                        currentVisIdx = v;
                        break;
                    }
                }

                var nextVisIdx = 0;
                if (currentVisIdx === -1) {
                    nextVisIdx = (keyCode === 38) ? (visibleRows.length - 1) : 0;
                } else {
                    if (keyCode === 40) {
                        nextVisIdx = Math.min(currentVisIdx + 1, visibleRows.length - 1);
                    } else {
                        nextVisIdx = Math.max(currentVisIdx - 1, 0);
                    }
                }

                var nextRow = visibleRows[nextVisIdx];
                if (nextRow) {
                    focusedRowId = parseInt(String(nextRow.getAttribute('data-row-id')), 10);
                    updateRowFocus(true);
                }
            } else if (keyCode === 32) { // Space
                if (!workspaceCommandsReady()) return;
                if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                if (focusedRowId !== null) {
                    var fRow = (typeof findTableRowById === 'function') ? findTableRowById(focusedRowId) : ((focusedRowId >= 0 && focusedRowId < tableRows.length) ? tableRows[focusedRowId] : null);
                    var fRowId = (fRow && fRow.getAttribute('data-row-id')) || String(focusedRowId);
                    var cIds = fRow ? getRowGroupIds(fRow) : [fRowId];
                    var isCurrentlySelected = cIds.some(function(id) { return selectedRowIdsMap.hasOwnProperty(id); });
                    for (var c = 0; c < cIds.length; c++) {
                        if (isCurrentlySelected) {
                            delete selectedRowIdsMap[cIds[c]];
                        } else {
                            selectedRowIdsMap[cIds[c]] = true;
                        }
                    }
                    if (isCurrentlySelected) {
                        for (var cp = 0; cp < cIds.length; cp++) {
                            pruneActiveTokensByRowOrLemma(cIds[cp]);
                        }
                    }
                    syncSelectionsToCardsAndState();
                    lastClickedRowId = resolveInteractiveRowFocus(fRowId, !isCurrentlySelected);
                    hasInteractiveFocus = lastClickedRowId !== null ||
                        getVisibleActiveTokenSelections().length > 0;
                    updateRowStyles();
                    updateBidirectionalHighlights();
                    notifyAHKSelection();
                }
            } else if (keyCode === 113) { // F2
                var cellToEdit = null;
                if (lastHoveredCell && lastHoveredCell.parentElement) {
                    var rId = parseInt(String(lastHoveredCell.parentElement.getAttribute('data-row-id')));
                    if (rId === focusedRowId) {
                        cellToEdit = lastHoveredCell;
                    }
                }
                if (!cellToEdit && lastClickedCell && lastClickedCell.parentElement) {
                    var rId = parseInt(String(lastClickedCell.parentElement.getAttribute('data-row-id')));
                    if (rId === focusedRowId) {
                        cellToEdit = lastClickedCell;
                    }
                }
                if (!cellToEdit && focusedRowId !== null) {
                    var activeRow = null;
                    for (var k = 0; k < tableRows.length; k++) {
                        if (tableRows[k].getAttribute('data-row-id') === String(focusedRowId)) {
                            activeRow = tableRows[k];
                            break;
                        }
                    }
                    if (activeRow) {
                        var tds = activeRow.getElementsByTagName('td');
                        for (var k = 0; k < tds.length; k++) {
                            if (tds[k].classList.contains('editable')) {
                                cellToEdit = tds[k];
                                break;
                            }
                        }
                    }
                }
                if (cellToEdit) {
                    makeEditable(cellToEdit);
                }
            }
        });

        addEvent(document, 'click', function(e) {
            if (justFinishedDrag) {
                justFinishedDrag = false;
                window.__deskJustFinishedDrag = false;
                return;
            }
        });

        function clearAllSelections() {
            if (!workspaceCommandsReady()) return;
            settleActiveTokenDrag(false);
            selectedRowIdsMap = {};
            selectedOrphanWordIdxsMap = {};
            hasInteractiveFocus = false;
            if (window.AppState) {
                clearActiveCardTokenSelections();
            }
            if (typeof saveActiveTokenFocus === 'function') {
                saveActiveTokenFocus();
            }
            if (window.clearMVPBookmarks) window.clearMVPBookmarks();
            syncSelectionsToCardsAndState();
            lastClickedRowId = null;
            updateRowStyles();
            updateBidirectionalHighlights();
        }
        window.clearAllSelections = clearAllSelections;

        window.clearAllSelectionsAndNotify = function() {
            clearAllSelections();
            notifyAHKSelection();
            if (window.forceRepaint) window.forceRepaint();
        };

        function currentTableRowsList() {
            if (typeof tableRows !== 'undefined' && tableRows && tableRows.length > 0) return tableRows;
            var lt = document.getElementById('lemma-table');
            if (!lt) return [];
            return Array.prototype.slice.call(lt.querySelectorAll('tbody tr[data-row-id], tr[data-row-id]'));
        }

        function isRowCurrentlySelected(row) {
            if (!row || row.getAttribute('data-deleted') === 'true') return false;
            var ids = getRowGroupIds(row);
            for (var i = 0; i < ids.length; i++) {
                if (selectedRowIdsMap.hasOwnProperty(ids[i])) return true;
            }
            return false;
        }

        function findSelectedRowIdById(candidateId) {
            if (candidateId === null || candidateId === undefined || isNaN(candidateId)) return null;
            var candidateStr = String(candidateId);
            var rows = currentTableRowsList();
            for (var i = 0; i < rows.length; i++) {
                if (String(rows[i].getAttribute('data-row-id')) === candidateStr && isRowCurrentlySelected(rows[i])) {
                    return candidateId;
                }
            }
            return null;
        }

        function findRemainingSelectedRowId() {
            var preserved = findSelectedRowIdById(focusedRowId);
            if (preserved !== null) return preserved;
            preserved = findSelectedRowIdById(lastClickedRowId);
            if (preserved !== null) return preserved;
            var rows = currentTableRowsList();
            for (var i = 0; i < rows.length; i++) {
                if (isRowCurrentlySelected(rows[i])) {
                    var parsed = parseInt(String(rows[i].getAttribute('data-row-id')), 10);
                    if (!isNaN(parsed)) return parsed;
                }
            }
            return null;
        }

        function resolveInteractiveRowFocus(preferredRowId, selecting) {
            if (selecting) {
                var parsed = parseInt(String(preferredRowId), 10);
                if (!isNaN(parsed)) return parsed;
            }
            return findRemainingSelectedRowId();
        }

        function findTableRowForSelection(rowIdStr) {
            var direct = document.querySelector('#lemma-table tr[data-row-id="' + rowIdStr + '"]');
            if (direct) return direct;
            var rows = currentTableRowsList();
            for (var i = 0; i < rows.length; i++) {
                if (getRowGroupIds(rows[i]).indexOf(rowIdStr) !== -1) return rows[i];
            }
            return null;
        }

        /** @param {number|string} rowId @param {boolean=} forceState */
        function toggleRowSelection(rowId, forceState) {
            if (!workspaceCommandsReady()) return;
            var rIdStr = String(rowId);
            var targetRow = findTableRowForSelection(rIdStr);
            if (isLookupMode()) {
                var targetSentence = targetRow && targetRow.getAttribute('data-sentence-idx');
                var targetToken = targetRow && targetRow.getAttribute('data-token-order');
                if (!/^[0-9]+$/.test(targetSentence || '') || Number(targetSentence) < 1 || !/^[0-9]+$/.test(targetToken || '')) {
                    window.showToast('Selection unavailable: missing occurrence identity', 'error');
                    updateRowStyles();
                    return;
                }
            }
            var constituentIds = targetRow ? getRowGroupIds(targetRow) : [rIdStr];
            var willSelect = (forceState !== undefined)
                ? Boolean(forceState)
                : !constituentIds.some(function(id) { return selectedRowIdsMap.hasOwnProperty(id); });
            for (var c = 0; c < constituentIds.length; c++) {
                if (willSelect) selectedRowIdsMap[constituentIds[c]] = true;
                else delete selectedRowIdsMap[constituentIds[c]];
            }
            syncSelectionsToCardsAndState();
            if (!willSelect) {
                for (var p = 0; p < constituentIds.length; p++) {
                    pruneActiveTokensByRowOrLemma(constituentIds[p]);
                }
            }
            var anchorId = targetRow ? targetRow.getAttribute('data-row-id') : rIdStr;
            var nextRowFocus = resolveInteractiveRowFocus(anchorId, willSelect);
            lastClickedRowId = nextRowFocus;
            focusedRowId = nextRowFocus;
            hasInteractiveFocus = nextRowFocus !== null ||
                getVisibleActiveTokenSelections().length > 0;
            updateRowStyles();
            updateBidirectionalHighlights();
        }
        window.toggleRowSelection = toggleRowSelection;
        window.getFocusedRowId = function() { return focusedRowId; };
        window.resetRowSelectionAnchors = function() {
            lastClickedRowId = null;
            focusedRowId = null;
            lastClickedVisualIdx = -1;
            hasInteractiveFocus = false;
        };

        function updateEmptySelectionState() {
            var isAnyDragging = (typeof isDragSelecting !== 'undefined' && isDragSelecting) ||
                                (typeof isTokenDragSelecting !== 'undefined' && isTokenDragSelecting);
            var lt = document.getElementById('lemma-table');
            var isDragging = isAnyDragging || (lt && lt.classList.contains('kw-table-dragging'));
            var emptyRow = document.getElementById('kw-empty-selection-row');

            if (isDragging) {
                if (emptyRow && emptyRow.parentNode) {
                    emptyRow.parentNode.removeChild(emptyRow);
                }
                return;
            }

            if (!lt) return;
            var tbody = (lt.querySelector('tbody'));
            if (!tbody) return;

            var isFilterActive = !!(window.AppState && window.AppState.filterSelectedOnly);

            if (!isFilterActive) {
                if (emptyRow && emptyRow.parentNode) {
                    emptyRow.parentNode.removeChild(emptyRow);
                }
                return;
            }

            var selectedRows = (tbody.querySelectorAll('tr[data-selected="1"]'));
            if (selectedRows.length === 0) {
                if (!emptyRow) {
                    emptyRow = document.createElement('tr');
                    emptyRow.id = 'kw-empty-selection-row';
                    emptyRow.className = 'kw-empty-selection-row kw-empty-visible';
                    emptyRow.setAttribute('data-testid', 'kw-empty-selection-row');
                    emptyRow.innerHTML = (
                        '<td colspan="100" class="kw-empty-selection-cell">' +
                        '<span>No items selected. Click words in the text above to select them, or ' +
                        '<button type="button" id="kw-btn-empty-clear-filter" data-testid="kw-btn-empty-clear-filter" class="kw-empty-clear-filter-btn">show all words</button>.</span>' +
                        '</td>'
                    );
                    tbody.appendChild(emptyRow);
                } else {
                    emptyRow.classList.add('kw-empty-visible');
                    emptyRow.style.display = '';
                    if (emptyRow.parentNode !== tbody) {
                        tbody.appendChild(emptyRow);
                    }
                }
            } else {
                if (emptyRow && emptyRow.parentNode) {
                    emptyRow.parentNode.removeChild(emptyRow);
                }
            }
        }
        window.updateEmptySelectionState = updateEmptySelectionState;

        function updateRowStyles() {
            if (window.WorkspaceTabs && typeof window.WorkspaceTabs.getActiveCard === 'function') {
                var activeC = window.WorkspaceTabs.getActiveCard();
                if (activeC) {
                    activeC.selected_ids = [];
                    for (var sk in selectedRowIdsMap) {
                        if (selectedRowIdsMap.hasOwnProperty(sk)) {
                            activeC.selected_ids.push(sk);
                        }
                    }
                }
            }
            if (typeof tableRows === 'undefined' || !tableRows || tableRows.length === 0) {
                var lt = document.getElementById('lemma-table');
                if (lt) {
                    var tbodies = lt.getElementsByTagName('tbody');
                    var rowsContainer = tbodies.length > 0 ? tbodies[0] : lt;
                    var trs = rowsContainer.getElementsByTagName('tr');
                    var freshRows = [];
                    for (var r = 0; r < trs.length; r++) {
                        if (trs[r].getAttribute('data-row-id') !== null) {
                            freshRows.push(trs[r]);
                        }
                    }
                    tableRows = freshRows;
                } else {
                    return;
                }
            }
            for (var i = 0; i < tableRows.length; i++) {
                var row = tableRows[i];
                var rowIdStr = String(row.getAttribute('data-row-id'));
                var isDeleted = row.getAttribute('data-deleted') === 'true';
                var isSel = !isDeleted && selectedRowIdsMap.hasOwnProperty(rowIdStr);
                if (!isDeleted && !isSel) {
                    var cIds = getExtraRowIds(row);
                    for (var c = 0; c < cIds.length; c++) {
                        if (selectedRowIdsMap.hasOwnProperty(cIds[c])) {
                            isSel = true;
                            break;
                        }
                    }
                }
                if (isSel) {
                    row.classList.add('selected');
                    row.classList.add('kw-row-selected');
                    row.setAttribute('data-selected', '1');
                } else {
                    row.classList.remove('selected');
                    row.classList.remove('kw-row-selected');
                    row.setAttribute('data-selected', '0');
                }
                var isAnyDragging = isDragSelecting || isTokenDragSelecting;
                if (!isAnyDragging) {
                    row.setAttribute('data-filter-hidden', String(isSel ? '0' : '1'));
                }
                var cb = row.querySelector('input.kw-tag-checkbox') || row.querySelector('input[type="checkbox"]');
                if (cb && cb.checked !== isSel) {
                    cb.checked = isSel;
                }
            }
            if (typeof updateToolbarState === 'function') {
                updateToolbarState();
            }
            if (typeof updateEmptySelectionState === 'function') {
                updateEmptySelectionState();
            }
            updateRowFocus();
        }

        /** @param {boolean} [reveal] */
        function updateRowFocus(reveal) {
            for (var i = 0; i < tableRows.length; i++) {
                var row = tableRows[i];
                var rowId = parseInt(String(row.getAttribute('data-row-id')), 10);
                if (rowId === focusedRowId) {
                    row.classList.add('focused-row');
                    if (reveal && row.scrollIntoView) {
                        row.scrollIntoView({ block: 'nearest' });
                    }
                } else {
                    row.classList.remove('focused-row');
                }
            }
        }

        /** @param {HTMLElement} element @param {string|null} title */
        function setOccurrenceTitle(element, title) {
            if (title) element.setAttribute('title', String(title));
            else element.removeAttribute('title');
        }

        function restoreOccurrenceCell(td, cell, translation) {
            var original = td.getAttribute('data-orig-html') || '';
            if (cell.innerHTML !== original) cell.innerHTML = original;
            var provenance = translation ? td.getAttribute('data-provenance') : '';
            var title = provenance ? formatTranslationCellTooltip(cell.textContent || '', provenance) : td.getAttribute('data-orig-title');
            setOccurrenceTitle(td, title);
            if (cell !== td) setOccurrenceTitle(cell, provenance ? title : cell.getAttribute('data-orig-title'));
        }

        /** @param {HTMLElement} tr */
        function applyOccurrenceRow(tr) {
            if (!tr || !tr.hasAttribute('data-occ')) return;
            var sels = getVisibleActiveTokenSelections();
            var cellMap = { 'col-inflected': 'form', 'col-translation': 'trans', 'col-morphology': 'morph', 'col-pos': 'pos' };
            var occ = null;
            try { occ = JSON.parse(tr.getAttribute('data-occ') || 'null'); }
            catch (e) {
                console.error('[Occurrence] Malformed data-occ JSON:', e);
                throw e;
            }
            var picked = [];
            if (occ) {
                var keys = [];
                for (var s = 0; s < sels.length; s++) {
                    var k = String(sels[s].visual_idx);
                    if (occ.hasOwnProperty(k) && keys.indexOf(k) === -1) keys.push(k);
                }
                keys.sort(function(a, b) { return parseInt(String(a), 10) - parseInt(String(b), 10); });
                for (var q = 0; q < keys.length; q++) picked.push(occ[keys[q]]);
            }
            for (var cls in cellMap) {
                if (!cellMap.hasOwnProperty(cls)) continue;
                var td = (tr.querySelector('td.' + cls));
                if (!td) continue;
                if (td.classList.contains('editing') || td.classList.contains('dirty')) continue;
                var cell = (td.querySelector('.scrollable-cell')) || td;
                if (!td.hasAttribute('data-orig-html')) td.setAttribute('data-orig-html', String(cell.innerHTML));
                if (!td.hasAttribute('data-orig-title')) td.setAttribute('data-orig-title', String(td.getAttribute('title') || ''));
                if (cell !== td && !cell.hasAttribute('data-orig-title')) cell.setAttribute('data-orig-title', String(cell.getAttribute('title') || ''));

                if (picked.length === 0) {
                    restoreOccurrenceCell(td, cell, cls === 'col-translation');
                    continue;
                }
                var vals = [];
                for (var p = 0; p < picked.length; p++) {
                    var v = (picked[p][cellMap[cls]] || '').trim();
                    if (v && vals.indexOf(v) === -1) vals.push(v);
                }
                if (vals.length === 0) {
                    restoreOccurrenceCell(td, cell, cls === 'col-translation');
                } else {
                    var newTooltip = '';
                    if (cls === 'col-pos') {
                        var posOrder = getConfiguredPosDisplayOrder();
                        vals.sort(function(a, b) {
                            var oa = (posOrder[a] !== undefined) ? posOrder[a] : 99;
                            var ob = (posOrder[b] !== undefined) ? posOrder[b] : 99;
                            if (oa !== ob) return oa - ob;
                            return a < b ? -1 : (a > b ? 1 : 0);
                        });
                        cell.textContent = vals.join(', ');
                        newTooltip = vals.map(function(p) {
                            return formatPosTooltip(p);
                        }).join(', ');
                    } else if (cls === 'col-morphology') {
                        cell.textContent = vals.join('; ');
                        newTooltip = vals.join('; ');
                    } else if (cls === 'col-translation') {
                        cell.textContent = vals.join(', ');
                        var prov = td.getAttribute('data-provenance');
                        newTooltip = vals.join(', ');
                        if (prov) {
                            var pTitle = (typeof formatProvenanceTooltip === 'function') ? formatProvenanceTooltip(prov) : ((window.formatProvenanceTooltip) ? window.formatProvenanceTooltip(prov) : prov);
                            newTooltip += ' (' + (pTitle || prov) + ')';
                        }
                    } else if (cls === 'col-inflected') {
                        cell.textContent = vals.join(', ');
                        var formsStr = vals.join(', ');
                        var boldHeader = (typeof toUnicodeBold === 'function') ? toUnicodeBold(formsStr) : (window.toUnicodeBold ? window.toUnicodeBold(formsStr) : formsStr);
                        var sentList = [];
                        for (var q = 0; q < picked.length; q++) {
                            if (picked[q].inflected_tooltip) {
                                var rawTip = picked[q].inflected_tooltip;
                                var sentPart = (rawTip.indexOf('\n') !== -1) ? rawTip.slice(rawTip.indexOf('\n') + 1).trim() : rawTip.trim();
                                if (sentPart && sentList.indexOf(sentPart) === -1) {
                                    sentList.push(sentPart);
                                }
                            }
                        }
                        if (sentList.length > 1) {
                            var numbered = sentList.map(function(s, idx) { return '[' + (idx + 1) + '] ' + s; });
                            newTooltip = boldHeader ? (boldHeader + '\n' + numbered.join('\n')) : numbered.join('\n');
                        } else if (sentList.length === 1) {
                            newTooltip = boldHeader ? (boldHeader + '\n' + sentList[0]) : sentList[0];
                        } else {
                            newTooltip = boldHeader || formsStr;
                        }
                    }

                    if (newTooltip) {
                        td.setAttribute('title', String(newTooltip));
                        if (cell !== td) cell.setAttribute('title', String(newTooltip));
                    }
                }
            }
        }
        window.applyOccurrenceRow = applyOccurrenceRow;

        function applyOccurrenceView() {
            var rows = (document.querySelectorAll('tr[data-occ]'));
            for (var r = 0; r < rows.length; r++) {
                applyOccurrenceRow(rows[r]);
            }
        }
        window.applyOccurrenceView = applyOccurrenceView;

        function rowHighlightGroup(tr, lemmaLookup) {
            var ids = getRowGroupIds(tr);
            var lookup = lemmaLookup || getLemmaByRowId;
            return { ids: ids, lemmas: ids.map(function(id) { return String(lookup(id) || '').trim().toLowerCase(); }) };
        }

        function collectCompoundVisualIndices(span, cache, knownKey) {
            var key = knownKey !== undefined ? knownKey : String(span.getAttribute('data-word-idx'));
            if (!cache[key]) {
                var siblings = findCompoundSiblingSpans(span);
                if (siblings.length === 1 && siblings[0] === span) {
                    cache[key] = [key];
                } else {
                    var indices = [];
                    for (var s = 0; s < siblings.length; s++) {
                        indices.push(siblings[s] === span ? key : String(siblings[s].getAttribute('data-word-idx')));
                    }
                    for (var k = 0; k < indices.length; k++) {
                        cache[indices[k]] = indices;
                    }
                }
            }
            return cache[key];
        }

        function rowHighlightTokenData(token) {
            return {
                rowIds: (token.row_ids || []).map(String),
                lemma: String(token.lemma || token.lower_clean || '').trim().toLowerCase(),
                partnersByRow: token.bound_visual_idxs_by_row || {}
            };
        }

        function collectRowHighlightOccurrences(tokensByVisual, spanEntries) {
            var activeSentence = window.WorkspaceTabs ? window.WorkspaceTabs.getActiveSentenceIdx() : 0;
            var compounds = {};
            var list = spanEntries || Array.prototype.map.call(document.querySelectorAll('#source-container span.word'), function(span) {
                return { span: span, visual: String(span.getAttribute('data-word-idx')) };
            });
            return list.map(function(entry) {
                var span = entry.span;
                var visual = entry.visual;
                var token = tokensByVisual[visual] || {};
                var sentence = span.getAttribute('data-sentence-idx') || token.source_sentence_idx;
                var occurrence = rowHighlightTokenData(token);
                occurrence.visual = visual;
                occurrence.renderable = sourceSpanIsRendered(span) && (activeSentence === 0 || String(sentence) === String(activeSentence));
                occurrence.compoundVisuals = collectCompoundVisualIndices(span, compounds, visual);
                return occurrence;
            });
        }

        // Pure: preserve every group owner when constituent row IDs overlap.
        function indexHighlightGroups(groups) {
            var byRow = {};
            groups.forEach(function(group, index) {
                group.ids.forEach(function(id) {
                    if (!byRow[id]) byRow[id] = [];
                    byRow[id].push(index);
                });
            });
            return byRow;
        }

        function boundGroupVisuals(occurrence, group, byVisual) {
            var visuals = [occurrence.visual];
            group.ids.forEach(function(id) {
                visuals = visuals.concat(occurrence.partnersByRow[id] || []);
            });
            occurrence.compoundVisuals.forEach(function(visual) {
                var sibling = byVisual[visual];
                if (sibling && sibling.rowIds.some(function(id) { return group.ids.indexOf(id) !== -1; })) visuals.push(visual);
            });
            return visuals;
        }

        function claimHighlightGroups(occurrence, groups, byRow, byVisual, claimed, primary) {
            if (!occurrence.renderable) return;
            occurrence.rowIds.forEach(function(id) {
                (byRow[id] || []).forEach(function(index) {
                    if (claimed[index]) return;
                    claimed[index] = true;
                    boundGroupVisuals(occurrence, groups[index], byVisual).forEach(function(visual) { primary[visual] = true; });
                });
            });
        }

        // Pure: inputs are plain records in source DOM order; roles never mutate selection.
        function resolveRowHighlightRoles(occurrences, groups, sameLemmaOn) {
            var byRow = indexHighlightGroups(groups), byVisual = {}, primary = {}, claimed = {}, lemmas = {}, roles = {};
            groups.forEach(function(group) { group.lemmas.forEach(function(lemma) { if (lemma) lemmas[lemma] = true; }); });
            occurrences.forEach(function(occurrence) { byVisual[occurrence.visual] = occurrence; });
            occurrences.forEach(function(occurrence) { claimHighlightGroups(occurrence, groups, byRow, byVisual, claimed, primary); });
            occurrences.forEach(function(occurrence) {
                var selected = occurrence.rowIds.some(function(id) { return !!byRow[id]; }) || !!lemmas[occurrence.lemma];
                var role = sameLemmaOn && selected ? 'peer' : 'baseline';
                roles[occurrence.visual] = primary[occurrence.visual] ? 'primary' : role;
            });
            return roles;
        }

        function applyRowHighlightRole(span, role) {
            if (!span || role === 'baseline') return;
            if (role === 'peer') {
                span.classList.add('lemma-peer-highlight');
            } else if (span.classList.contains('highlight-purple')) {
                span.classList.add('highlight-purple-active');
            } else if (span.classList.contains('highlight-orange')) {
                span.classList.add('highlight-orange-active');
            }
        }

        function buildPerPassLemmaIndex(rows) {
            var index = Object.create(null);
            for (var i = 0; i < rows.length; i++) {
                var tr = rows[i];
                var lem = getRowLemma(tr);
                if (!lem) continue;
                var grp = getRowGroupIds(tr);
                for (var g = 0; g < grp.length; g++) {
                    if (!index[grp[g]]) index[grp[g]] = lem;
                }
            }
            if (window.WorkspaceTabs && typeof window.WorkspaceTabs.getCards === 'function') {
                var cardsList = window.WorkspaceTabs.getCards();
                if (cardsList && cardsList.length > 0) {
                    for (var c = 0; c < cardsList.length; c++) {
                        var words = cardsList[c].words;
                        if (!words) continue;
                        for (var w = 0; w < words.length; w++) {
                            var wObj = words[w];
                            var wLem = (wObj.lemma || '').trim().toLowerCase();
                            if (!wLem) continue;
                            var rStr = String(wObj.row_id);
                            if (!index[rStr]) index[rStr] = wLem;
                            if (wObj.all_row_ids) {
                                for (var a = 0; a < wObj.all_row_ids.length; a++) {
                                    var aStr = String(wObj.all_row_ids[a]);
                                    if (!index[aStr]) index[aStr] = wLem;
                                }
                            }
                        }
                    }
                }
            }
            return index;
        }

        // Pure: classify whether a table-selected highlight group already has an active token owner.
        function isHighlightGroupCoveredByActiveTokens(group, activeTokenRowIds, activeLemmas) {
            for (var i = 0; i < group.ids.length; i++) {
                if (activeTokenRowIds[String(group.ids[i])]) return true;
            }
            for (var j = 0; j < group.lemmas.length; j++) {
                var lem = String(group.lemmas[j] || '').trim().toLowerCase();
                if (lem && activeLemmas[lem]) return true;
            }
            return false;
        }

        function filterRowOnlyHighlightGroups(groups, activeTokenRowIds, activeLemmas) {
            return groups.filter(function(group) {
                return !isHighlightGroupCoveredByActiveTokens(group, activeTokenRowIds, activeLemmas);
            });
        }

        function tokenHasSelectedOwner(token, isOrphanSelected, selectedRowIdsMap, activeTargetRowIds) {
            if (isOrphanSelected) return true;
            var rowIds = (token.atomic_row_ids && token.atomic_row_ids.length > 0) ? token.atomic_row_ids : (token.row_ids || []);
            if (rowIds.length === 0) return true;
            for (var i = 0; i < rowIds.length; i++) {
                var id = rowIds[i];
                if (selectedRowIdsMap[String(id)] || activeTargetRowIds[parseInt(String(id), 10)]) return true;
            }
            return false;
        }

        function collectActivePrimaryVisuals(activeTokens, spanByVidx, tokByVidx, selectedRowIdsMap, activeTargetRowIds) {
            var primaries = {};
            for (var i = 0; i < activeTokens.length; i++) {
                var item = activeTokens[i];
                var vKey = String(item.visual_idx);
                var span = spanByVidx[vKey];
                var tok = tokByVidx[vKey];
                var isOrphan = Boolean(selectedOrphanWordIdxsMap && selectedOrphanWordIdxsMap[vKey]);
                if (tok && !tokenHasSelectedOwner(tok, isOrphan, selectedRowIdsMap, activeTargetRowIds)) {
                    continue;
                }
                primaries[vKey] = true;
                if (span && typeof findRelatedTokenSpans === 'function') {
                    var relSpans = findRelatedTokenSpans(span);
                    for (var r = 0; r < relSpans.length; r++) {
                        var relKey = String(relSpans[r].getAttribute('data-word-idx'));
                        primaries[relKey] = true;
                    }
                }
                if (span && tok && !tok.atomic_row_ids && !tok.compound_row_ids &&
                    tok.row_ids && tok.row_ids.length > 1 && typeof findCompoundSiblingSpans === 'function') {
                    var compSpans = findCompoundSiblingSpans(span);
                    var tokRowSig = tok.row_ids.join(',');
                    for (var cs = 0; cs < compSpans.length; cs++) {
                        var csKey = String(compSpans[cs].getAttribute('data-word-idx'));
                        var csTok = tokByVidx[csKey];
                        if (csTok && !csTok.atomic_row_ids && !csTok.compound_row_ids &&
                            csTok.row_ids && csTok.row_ids.join(',') === tokRowSig) {
                            primaries[csKey] = true;
                        }
                    }
                }
            }
            return primaries;
        }

        function spanMatchesActivePeer(span, td, activeLemmas, activeCompoundSurfaces, fastRowLemma, isCompoundRow) {
            var sClean = ((td && (td.lower_clean || td.text)) || span.getAttribute('data-lower-clean') || span.textContent || '').trim().toLowerCase();
            var sLem = ((td && td.lemma) || sClean || '').trim().toLowerCase();
            if (sLem && activeLemmas[sLem]) return true;
            if (sClean && activeCompoundSurfaces[sClean] && td) {
                var isCompoundCandidate = Array.isArray(td.atomic_row_ids) && td.atomic_row_ids.length === 0 &&
                    ((td.compound_row_ids && td.compound_row_ids.length > 0) || (td.row_ids && td.row_ids.length > 0));
                if (isCompoundCandidate) return true;
            }
            if (!td) return false;
            var tdRows = (td.atomic_row_ids && td.atomic_row_ids.length > 0)
                ? td.atomic_row_ids
                : (td.row_ids || []).filter(function(r) { return !isCompoundRow(r, td); });
            for (var i = 0; i < tdRows.length; i++) {
                var tdLem = fastRowLemma(tdRows[i]);
                if (tdLem && activeLemmas[tdLem]) return true;
            }
            return false;
        }

        function updateBidirectionalHighlights() {
            applyOccurrenceView();
            var tokByVidx = {},  spanByVidx = {},  sentByRowId = {},  spanEntries = [];
            for (var m = 0; m < tokenMap.length; m++) {
                var t = tokenMap[m];
                tokByVidx[String(t.visual_idx)] = t;
                if (t.row_ids && t.sentence_idx !== undefined && t.sentence_idx !== null) {
                    for (var r = 0; r < t.row_ids.length; r++) {
                        var k = String(t.row_ids[r]);
                        if (!sentByRowId.hasOwnProperty(k)) sentByRowId[k] = t.sentence_idx;
                    }
                }
            }
            for (var i = 0; i < tokenSpans.length; i++) {
                var span = tokenSpans[i];
                var sk = String(span.getAttribute('data-word-idx'));
                spanEntries.push({ span: span, visual: sk });
                if (!spanByVidx.hasOwnProperty(sk)) spanByVidx[sk] = span;
                removeClass(span, 'highlight-orange-active');
                removeClass(span, 'highlight-purple-active');
                removeClass(span, 'active-subtoken');
                removeClass(span, 'lemma-peer-highlight');
            }

            var visibleActiveTokens = getVisibleActiveTokenSelections(tokByVidx);
            var hasActiveTokens = visibleActiveTokens.length > 0;
            var isSameLemmaOn = !!(window.AppState && window.AppState.highlightSameLemma);
            var displayActiveFocus = !(window.__CONFIG__ && window.__CONFIG__.state_authority === 'sqlite') ||
                hasActiveTokens || lastClickedRowId !== null || focusedRowId !== null || hasInteractiveFocus;

            var activeTargetRowIds = {};
            var selectedHighlightGroups = [];
            var deleted = deletedRowIds();
            for (var rId in selectedRowIdsMap) {
                if (!selectedRowIdsMap.hasOwnProperty(rId) || deleted[String(rId)]) continue;
                var rowId = parseInt(String(rId), 10);
                if (!isNaN(rowId)) activeTargetRowIds[rowId] = true;
            }
            var curTableRows = (typeof tableRows !== 'undefined' && tableRows && tableRows.length > 0)
                ? tableRows
                : (document.querySelectorAll('#lemma-table tbody tr[data-row-id], #lemma-table tr[data-row-id]'));
            var passLemmaByRowId = buildPerPassLemmaIndex(curTableRows);
            function fastRowLemma(rid) {
                if (rid === undefined || rid === null) return '';
                return passLemmaByRowId[String(rid)] || '';
            }
            for (var i = 0; i < curTableRows.length; i++) {
                var tr = curTableRows[i];
                if (tr.getAttribute('data-deleted') === 'true') continue;
                var trId = String(tr.getAttribute('data-row-id'));
                var trSelected = tr.classList.contains('selected') || tr.classList.contains('kw-row-selected') || tr.getAttribute('data-selected') === '1' || selectedRowIdsMap.hasOwnProperty(trId);
                if (trSelected) {
                    selectedHighlightGroups.push(rowHighlightGroup(tr, fastRowLemma));
                    var groupIds = getRowGroupIds(tr);
                    for (var gIdx = 0; gIdx < groupIds.length; gIdx++) {
                        var gInt = parseInt(String(groupIds[gIdx]), 10);
                        if (!isNaN(gInt)) activeTargetRowIds[gInt] = true;
                    }
                }
            }

            var activeLemmas = {};
            var activeCompoundSurfaces = {};
            var activeTokenRowIds = {};
            rebuildOrphanWordIdxsMap(tokByVidx);
            var isCompoundRow = /** @param {number|string} rVal @param {Token|null} tokObj */ function(rVal, tokObj) {
                if (!tokObj || !tokObj.compound_row_ids) return false;
                var rStr = String(rVal);
                for (var c = 0; c < tokObj.compound_row_ids.length; c++) {
                    if (String(tokObj.compound_row_ids[c]) === rStr) return true;
                }
                return false;
            };
            if (hasActiveTokens) {
                var addLem = function(lVal) {
                    if (!lVal) return;
                    var c = String(lVal).trim().toLowerCase();
                    if (c) activeLemmas[c] = true;
                };
                var markActiveRow = function(rVal) {
                    if (rVal !== undefined && rVal !== null) activeTokenRowIds[String(rVal)] = true;
                };
                var addRowLem = function(rVal) {
                    if (rVal === undefined || rVal === null) return;
                    activeTokenRowIds[String(rVal)] = true;
                    var rL = fastRowLemma(rVal);
                    if (rL) addLem(rL);
                };

                var markNonCompoundRow = function(rVal, itemObj, tokObj) {
                    if (rVal === undefined || rVal === null) return;
                    var rStr = String(rVal);
                    if (isCompoundRow(rStr, itemObj) || isCompoundRow(rStr, tokObj)) return;
                    markActiveRow(rStr);
                    addLem(fastRowLemma(rStr));
                };
                var markNonCompoundRows = function(rowIds, itemObj, tokObj) {
                    if (!rowIds) return;
                    for (var r = 0; r < rowIds.length; r++) {
                        markNonCompoundRow(rowIds[r], itemObj, tokObj);
                    }
                };

                for (var a = 0; a < visibleActiveTokens.length; a++) {
                    var item = visibleActiveTokens[a];
                    var vKey = String(item.visual_idx);
                    var vTok = tokByVidx[vKey];
                    var isCompoundOnlyItem = isDerivedOrphanTokenItem(item, tokByVidx);
                    var isBackedBySelection = isCompoundOnlyItem || !vTok ||
                        tokenHasSelectedOwner(vTok, isCompoundOnlyItem, selectedRowIdsMap, activeTargetRowIds);
                    if (!isBackedBySelection) continue;

                    if (item.lemma) addLem(item.lemma);
                    if (item.atomic_id !== undefined && item.atomic_id !== null) addRowLem(item.atomic_id);
                    if (item.atomic_row_ids) {
                        for (var r = 0; r < item.atomic_row_ids.length; r++) addRowLem(item.atomic_row_ids[r]);
                    }
                    if (isCompoundOnlyItem) {
                        var vSpan = spanByVidx[vKey];
                        var surf = ((vTok && (vTok.lower_clean || vTok.text)) ||
                            (vSpan && (vSpan.getAttribute('data-lower-clean') || vSpan.textContent)) || '').trim().toLowerCase();
                        if (surf) activeCompoundSurfaces[surf] = true;
                    }
                    markNonCompoundRows(item.row_ids, item, vTok);
                    markNonCompoundRow(item.row_id, item, vTok);
                    if (vTok) {
                        if (vTok.lemma) addLem(vTok.lemma);
                        if (vTok.atomic_row_ids) {
                            for (var r = 0; r < vTok.atomic_row_ids.length; r++) addRowLem(vTok.atomic_row_ids[r]);
                        }
                        markNonCompoundRows(vTok.row_ids, item, vTok);
                    }
                }
                for (var i = 0; i < curTableRows.length; i++) {
                    var trGroup = getRowGroupIds(curTableRows[i]);
                    if (trGroup.some(function(id) { return !!activeTokenRowIds[id]; })) {
                        trGroup.forEach(function(id) { activeTokenRowIds[id] = true; });
                    }
                }
            }
            if (window.AppState) window.AppState.activeLemmas = activeLemmas;

            if (!displayActiveFocus) return;

            var rowOnlyGroups = hasActiveTokens
                ? filterRowOnlyHighlightGroups(selectedHighlightGroups, activeTokenRowIds, activeLemmas)
                : selectedHighlightGroups;
            var rowHighlightRoles = rowOnlyGroups.length > 0
                ? resolveRowHighlightRoles(collectRowHighlightOccurrences(tokByVidx, spanEntries), rowOnlyGroups, isSameLemmaOn)
                : {};

            var activePrimaryVisuals = hasActiveTokens
                ? collectActivePrimaryVisuals(
                    visibleActiveTokens,
                    spanByVidx,
                    tokByVidx,
                    selectedRowIdsMap,
                    activeTargetRowIds
                )
                : {};

            for (var sIdx = 0; sIdx < spanEntries.length; sIdx++) {
                var entry = spanEntries[sIdx];
                var span = entry.span;
                var vKey = entry.visual;
                var td = tokByVidx[vKey] || null;
                var isOrphan = Boolean(selectedOrphanWordIdxsMap && selectedOrphanWordIdxsMap[vKey]);
                if (activePrimaryVisuals[vKey]) {
                    applyRowHighlightRole(span, 'primary');
                    if (isOrphan) span.classList.add('active-subtoken');
                    continue;
                }
                var rowRole = rowHighlightRoles[vKey] || 'baseline';
                if (rowRole === 'primary') {
                    applyRowHighlightRole(span, 'primary');
                    continue;
                }
                if (rowRole === 'peer') {
                    if (sourceSpanIsRendered(span)) applyRowHighlightRole(span, 'peer');
                    continue;
                }
                if (hasActiveTokens && isSameLemmaOn && sourceSpanIsRendered(span) &&
                    spanMatchesActivePeer(span, td, activeLemmas, activeCompoundSurfaces, fastRowLemma, isCompoundRow)) {
                    applyRowHighlightRole(span, 'peer');
                }
            }

            if (mousedownTargetSpan && mousedownTargetSpan.classList &&
                (mousedownTargetSpan.classList.contains('highlight-orange-active') || mousedownTargetSpan.classList.contains('highlight-purple-active'))) {
                var isCompoundSubtoken = typeof findCompoundSiblingSpans === 'function' && findCompoundSiblingSpans(mousedownTargetSpan).length > 1;
                if (isCompoundSubtoken) {
                    mousedownTargetSpan.classList.add('active-subtoken');
                }
            }
        }
        window.updateBidirectionalHighlights = updateBidirectionalHighlights;

        function deletedRowIds() {
            var deleted = {};
            Array.prototype.forEach.call(document.querySelectorAll('#lemma-table tr[data-deleted="true"]'), function(row) {
                getRowGroupIds(row).forEach(function(id) { deleted[String(id)] = true; });
            });
            return deleted;
        }
        /** @param {boolean=} extractTokenOrders */
        function getSelectedRowsArray(extractTokenOrders) {
            if (extractTokenOrders) {
                return getSelectedTokenOrdersArray();
            }
            var ids = Object.keys(selectedRowIdsMap), seen = {}, deleted = deletedRowIds();
            var selRows = (document.querySelectorAll('#lemma-table tbody tr.kw-row-selected, #lemma-table tbody tr.selected, #lemma-table tbody tr[data-selected="1"]'));
            Array.prototype.forEach.call(selRows, function(row) { ids.push(row.getAttribute('data-row-id')); });
            return ids.map(function(id) { return parseInt(String(id), 10); }).filter(function(id) {
                if (isNaN(id) || seen[id] || deleted[id]) return false;
                seen[id] = true;
                return true;
            });
        }

        /** Token-order projection helper for legacy callers; occurrence-aware mutations carry explicit coordinates. */
        function selectedTokenOrder(rowId) {
            var row = document.querySelector('tr[data-row-id="' + rowId + '"]');
            var value = row && row.getAttribute('data-token-order');
            if (value === null || value === undefined || value === '') value = rowId;
            var parsed = parseInt(String(value), 10);
            return isNaN(parsed) ? value : parsed;
        }
        function getSelectedTokenOrdersArray() {
            var deleted = deletedRowIds();
            return Object.keys(selectedRowIdsMap).filter(function(id) { return !deleted[id]; }).map(selectedTokenOrder);
        }
        window.getSelectedRowsArray = getSelectedRowsArray;
        window.getSelectedTokenOrdersArray = getSelectedTokenOrdersArray;

        /** Sync selection state to session persistence and native AHK host bridge when present. */
        function notifyAHKSelection() {
            if (!workspaceCommandsReady()) return;
            scheduleSelectionSave();
            if (window.WorkspaceTabs && typeof window.WorkspaceTabs.getActiveCard === 'function') {
                var curCard = window.WorkspaceTabs.getActiveCard();
                if (curCard) {
                    curCard.selected_ids = [];
                    for (var k in selectedRowIdsMap) {
                        if (selectedRowIdsMap.hasOwnProperty(k)) curCard.selected_ids.push(k);
                    }
                }
            }
            if (typeof updateToolbarState === 'function') {
                updateToolbarState();
            }
            if (window.ahkCall) {
                var selectedCsv = getSelectedRowsArray().join(',');
                var dirtyFlag = window.isDirty() ? 'true' : 'false';
                try {
                    window.ahkCall('selection', selectedCsv);
                    window.ahkCall('dirty', dirtyFlag);
                } catch(e) {
                    // Non-fatal: AHK host selection/dirty bridge may be absent or disconnected.
                    console.debug("[AHK] Host selection notification failed:", e);
                }
            }
        }
        window.notifyAHKSelection = notifyAHKSelection;

        function requirePairingHighlight() {
            if (window.PairingHighlight && typeof window.PairingHighlight.reevaluateRowPairingHighlight === 'function') {
                return window.PairingHighlight;
            }
            throw new Error('Desk runtime requires web/js/pairing-highlight.js');
        }

        function isPairingEditableColumn(colName, cell) {
            return requirePairingHighlight().isPairingEditableColumn(colName, cell, {
                lemmaCol: getConfiguredLemmaColName(),
                inflectedCol: getConfiguredInflectedColName()
            });
        }

        function reevaluateRowPairingHighlight(tr) {
            requirePairingHighlight().reevaluateRowPairingHighlight(tr, {
                tokenMap: tokenMap,
                getRowGroupIds: getRowGroupIds,
                findSemanticCell: findSemanticCell,
                lemmaColName: getConfiguredLemmaColName(),
                inflectedColName: getConfiguredInflectedColName(),
                hasPairedBoundVisuals: hasPairedBoundVisuals,
                updateRowStyles: updateRowStyles,
                updateBidirectionalHighlights: updateBidirectionalHighlights
            });
        }
        window.reevaluateRowPairingHighlight = reevaluateRowPairingHighlight;

        function setCellTooltipPair(cell, div, tipText) {
            if (tipText) {
                cell.setAttribute('title', String(tipText));
                div.setAttribute('title', String(tipText));
            } else {
                cell.removeAttribute('title');
                div.removeAttribute('title');
            }
        }

        function readTrSemanticText(tr, clsName, aliases) {
            if (!tr) return '';
            var td = findSemanticCell(tr, clsName, '', aliases);
            return td ? (td.textContent || td.innerText || '').trim() : '';
        }

        function applyLemmaCellTooltip(trParent, cell, div, value) {
            var curGen = readTrSemanticText(trParent, 'col-gender', ['WordSourceGender', 'gender']);
            var curPos = readTrSemanticText(trParent, 'col-pos', ['WordSourcePos', 'pos']);
            var cfgLang = window.AppConfig ? window.AppConfig.language : '';
            var activeLang = (typeof getSessionLang === 'function' ? getSessionLang() : '') || cfgLang;
            setCellTooltipPair(cell, div, formatLemmaTooltip(value, curGen, activeLang, curPos));
        }

        function applyInflectedCellTooltip(trParent, cell, div, value, tokenOrderVal) {
            var lemVal = readTrSemanticText(trParent, 'col-lemma', ['WordSource']);
            var cardSentenceText = (window.AppState ? window.AppState.sourceText : '') || '';
            setCellTooltipPair(cell, div, formatInflectedTooltip(cardSentenceText, value, tokenOrderVal, lemVal));
        }

        function applyEditableCellTooltip(trParent, cell, div, colName, value, tokenOrderVal) {
            if (colName === 'WordDestination' || cell.classList.contains('col-translation')) {
                setCellTooltipPair(cell, div, formatTranslationCellTooltip(value, cell.getAttribute('data-provenance')));
            } else if (colName === 'WordSource' || cell.classList.contains('col-lemma')) {
                applyLemmaCellTooltip(trParent, cell, div, value);
            } else if (colName === 'WordSourceInflectedForm' || cell.classList.contains('col-inflected')) {
                applyInflectedCellTooltip(trParent, cell, div, value, tokenOrderVal);
            }
        }

        function readRowTargetLemma(tr) {
            if (!tr) return '';
            var lemCell = findSemanticCell(tr, 'col-lemma', getConfiguredLemmaColName(), ['WordSource', 'lemma']);
            if (!lemCell) return '';
            var orig = lemCell.getAttribute('data-orig-text');
            if (orig !== null && String(orig).trim() !== '') return String(orig).trim();
            var sc = lemCell.querySelector ? lemCell.querySelector('.scrollable-cell') : null;
            var raw = sc ? (sc.textContent || sc.innerText || '') : (lemCell.textContent || lemCell.innerText || '');
            return String(raw).trim();
        }
        window.readRowTargetLemma = readRowTargetLemma;

        /** @param {HTMLElement} cell */
        function makeEditable(cell) {
            if (!workspaceCommandsReady()) return;
            if (cell.getElementsByTagName('input').length > 0) return;

            var scrollDiv = (cell.querySelector('.scrollable-cell'));
            var originalValue = scrollDiv ? (scrollDiv.textContent || scrollDiv.innerText) : (cell.textContent || cell.innerText || "");
            var colName = cell.getAttribute('data-col');
            var trParent = cell.parentElement;
            if (!trParent || !colName) throw new Error('Editable cell requires a row and column');
            var lemColName = getConfiguredLemmaColName();
            if ((colName === 'WordSource' || colName === lemColName || cell.classList.contains('col-lemma')) && !cell.hasAttribute('data-orig-text')) {
                cell.setAttribute('data-orig-text', String(originalValue || '').trim());
            }
            var targetLemma = readRowTargetLemma(trParent);
            var rowId = trParent.getAttribute('data-row-id');
            var tokenOrder = trParent.getAttribute('data-token-order');
            var sentenceIdx = trParent.getAttribute('data-sentence-idx');
            if (isLookupMode() || trParent.hasAttribute('data-occurrence-targets')) {
                var editTarget = getLookupEditTarget(trParent);
                if (!editTarget) {
                    window.showToast('Edit unavailable: select one occurrence before editing a merged row', 'error');
                    return;
                }
                tokenOrder = String(editTarget.token_order);
                sentenceIdx = String(editTarget.sentence_idx);
            }
            if (isLookupMode() && (!/^[0-9]+$/.test(tokenOrder || '') || !/^[0-9]+$/.test(sentenceIdx || '') || Number(sentenceIdx) < 1)) {
                window.showToast('Edit unavailable: missing or ambiguous occurrence identity', 'error');
                return;
            }
            var tokenOrderVal = /^[0-9]+$/.test(tokenOrder || '') ? Number(tokenOrder) : (tokenOrder || '');
            var sentIdxVal = /^[0-9]+$/.test(sentenceIdx || '') ? Number(sentenceIdx) : (sentenceIdx || '');

            var input = document.createElement('input');
            input.type = 'text';
            input.className = 'edit-input cell-editor';
            input.setAttribute('data-testid', 'kw-cell-editor');
            input.setAttribute('aria-label', 'Edit ' + String(colName || 'cell'));
            input.value = originalValue;

            cell.innerHTML = '';
            if (!cell.classList.contains('editing')) {
                cell.classList.add('editing');
            }
            cell.appendChild(input);
            input.focus();
            try {
                input.select();
            } catch(e) {
                // Non-fatal: input.select() can throw on hidden/detached inputs in legacy WebViews.
                console.debug("[Edit] Input text selection skipped:", e);
            }

            window.cancelActiveEdit = function() {
                window.cancelActiveEdit = null;
                window.commitActiveEdit = null;
                cell.innerHTML = '';
                var div = document.createElement('div');
                div.className = 'scrollable-cell';
                div.appendChild(document.createTextNode(originalValue));
                applyEditableCellTooltip(trParent, cell, div, colName, originalValue, tokenOrderVal);
                cell.appendChild(div);
                cell.classList.remove('editing');
                if (window.forceRepaint) window.forceRepaint();
            };

            function commit() {
                if (!window.cancelActiveEdit) return;
                window.cancelActiveEdit = null;
                window.commitActiveEdit = null;
                var newValue = input.value;
                cell.innerHTML = '';
                var div = document.createElement('div');
                div.className = 'scrollable-cell';
                div.appendChild(document.createTextNode(newValue));
                applyEditableCellTooltip(trParent, cell, div, colName, newValue, tokenOrderVal);
                cell.appendChild(div);
                cell.classList.remove('editing');
                if (newValue !== originalValue) {
                    var action = {
                        type: 'edit',
                        rowId: parseInt(String(rowId), 10),
                        tokenOrder: tokenOrderVal,
                        sentenceIdx: sentIdxVal,
                        column: String(colName),
                        oldValue: originalValue,
                        newValue: newValue,
                        targetLemma: targetLemma,
                        cell: cell
                    };
                    pushHistory(action);
                    rebuildDeltas();
                    touchedCells[rowId + '_' + colName] = true;
                    if (isPairingEditableColumn(colName, cell)) {
                        reevaluateRowPairingHighlight(trParent);
                    }
                    if (window.triggerAutoSaveOnEdit) window.triggerAutoSaveOnEdit();
                }
                if (window.forceRepaint) window.forceRepaint();
            }
            window.commitActiveEdit = commit;

            addEvent(input, 'keydown', function(e) {
                e = (e || window.event);
                var keyCode = e.keyCode;
                if (e.ctrlKey && keyCode === 65) { // Ctrl+A
                    if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                    input.select();
                } else if (keyCode === 13) { // Enter
                    if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                    commit();
                } else if (keyCode === 27) { // Escape
                    if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                    if (window.cancelActiveEdit) window.cancelActiveEdit();
                } else if (keyCode === 9) { // Tab
                    if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                    commit();

                    var tds = document.getElementsByTagName('td');
                    var editables = [];
                    for (var k = 0; k < tds.length; k++) {
                        if (tds[k].classList.contains('editable')) {
                            editables.push(tds[k]);
                        }
                    }

                    var idx = -1;
                    for (var k = 0; k < editables.length; k++) {
                        if (editables[k] === cell) {
                            idx = k;
                            break;
                        }
                    }
                    var nextIdx = e.shiftKey ? idx - 1 : idx + 1;
                    if (nextIdx >= 0 && nextIdx < editables.length) {
                        makeEditable(editables[nextIdx]);
                    }
                }
            });

            addEvent(input, 'blur', function() {
                commit();
            });
        }
        window.makeEditable = makeEditable;

        window.getSelectedRows = function() {
            return JSON.stringify(getSelectedRowsArray());
        };

        window.setSelectedRows = function(rowsJsonStr) {
            var arr;
            try {
                arr = JSON.parse(rowsJsonStr);
            } catch(e) {
                console.error("[Selection] Invalid rowsJsonStr in setSelectedRows:", e);
                return;
            }
            if (!Array.isArray(arr)) {
                console.error("[Selection] Expected JSON array in setSelectedRows");
                return;
            }
            selectedRowIdsMap = {};
            selectedOrphanWordIdxsMap = {};
            for (var i = 0; i < arr.length; i++) {
                var rId = String(arr[i]);
                selectedRowIdsMap[rId] = true;
            }
            syncSelectionsToCardsAndState();
            updateRowStyles();
            updateBidirectionalHighlights();
            if (window.forceRepaint) window.forceRepaint();
        };

        function scalarDeletionTarget(row) {
            var sentence = row.getAttribute('data-sentence-idx'), token = row.getAttribute('data-token-order');
            if (sentence === null && token === null && !SESSION_ZID) {
                return {sentence_idx: 1, token_order: Number(row.getAttribute('data-row-id'))};
            }
            if (!/^[0-9]+$/.test(String(sentence)) || Number(sentence) < 1 || !/^[0-9]+$/.test(String(token))) {
                throw new Error('Deletion requires an occurrence identity');
            }
            return {sentence_idx: Number(sentence), token_order: Number(token)};
        }
        function deletionRowTargets(row) {
            if (row.hasAttribute('data-occurrence-targets')) return getLookupRowTargets(row);
            return [scalarDeletionTarget(row)];
        }
        function collectDeletionTargets(selected) {
            var selectedIds = {}, seen = {}, targets = [];
            selected.forEach(function(id) { selectedIds[String(id)] = true; });
            tableRows.forEach(function(row) {
                if (row.getAttribute('data-deleted') === 'true' || !getRowGroupIds(row).some(function(id) { return selectedIds[String(id)]; })) return;
                var rowTargetLemma = readRowTargetLemma(row);
                deletionRowTargets(row).forEach(function(target) {
                    var targetLemma = (target && target.target_lemma) ? String(target.target_lemma).trim() : rowTargetLemma;
                    var key = target.sentence_idx + ':' + target.token_order + ':' + targetLemma.toLowerCase();
                    if (seen[key]) return;
                    seen[key] = true;
                    targets.push({row_id: Number(row.getAttribute('data-row-id')),
                        sentence_idx: Number(target.sentence_idx), token_order: Number(target.token_order),
                        target_lemma: targetLemma});
                });
            });
            return targets;
        }
        window.deleteSelectedRows = function() {
            if (!workspaceCommandsReady()) return;
            var targets = collectDeletionTargets(getSelectedRowsArray());
            if (targets.length === 0) return;
            var rowIds = targets.map(function(target) { return target.row_id; });
            resolveCommittedDeletionSelections(rowIds);
            var action = {
                type: 'delete',
                rowIds: rowIds,
                tokenOrders: targets.map(function(target) { return target.token_order; }),
                sentenceIndices: targets.map(function(target) { return target.sentence_idx; }),
                targetLemmas: targets.map(function(target) { return target.target_lemma || ''; }),
                beforeSelection: captureDeletionSelectionState(rowIds)
            };
            pushHistory(action);
            applyAction(action);
            rebuildDeltas();
            if (window.triggerAutoSaveOnEdit) window.triggerAutoSaveOnEdit();
        };

        /** @param {HistoryAction} action */
        function pushHistory(action) {
            recordUserIntent(action, true, true);
            historyStack.splice(historyIndex + 1);
            historyStack.push(action);
            historyIndex++;
        }

        /** @param {HistoryAction} action @param {string} value */
        function projectEditedValue(action, value) {
            projectCellValue(historyValues(action)[0], value);
        }

        function projectCellValue(target, value) {
            var cell = currentHistoryCell(target);
            if (!cell) return;
            cell.innerHTML = '';
            var div = document.createElement('div');
            div.className = 'scrollable-cell';
            div.textContent = value;
            cell.appendChild(div);
            applyEditableCellTooltip(cell.parentElement, cell, div, target.column, value, target.token_order);
            if (isPairingEditableColumn(target.column, cell) && cell.parentElement) {
                reevaluateRowPairingHighlight(cell.parentElement);
            }
        }

        function projectPendingEdits() {
            Object.keys(acknowledgedValues).forEach(function(key) {
                var intent = acknowledgedValues[key];
                if (intent.current !== intent.value && intent.delta.column !== '_delete') {
                    projectCellValue(intent.delta, intent.current);
                }
            });
            rebuildDeltas();
        }
        window.projectPendingEdits = projectPendingEdits;

        function committedSelectionRows() {
            var card = window.WorkspaceTabs && typeof window.WorkspaceTabs.getActiveCard === 'function'
                ? window.WorkspaceTabs.getActiveCard() : null;
            if (card) return card.words.map(function(word) {
                return {row_ids: [String(word.row_id)].concat(word.all_row_ids || []), selected: word.selected === '1' || word.selected === 1};
            });
            return tableRows.map(function(row) {
                var id = String(row.getAttribute('data-row-id'));
                return {row_ids: getRowGroupIds(row), selected: !!initialHighlights[id]};
            });
        }
        function findDeletionRows(rowIds) {
            var idMap = {};
            rowIds.forEach(function(id) { idMap[String(id)] = true; });
            return tableRows.filter(function(row) {
                return idMap[String(row.getAttribute('data-row-id'))];
            });
        }
        function captureDeletionSelectionState(rowIds) {
            var rowSelected = {};
            findDeletionRows(rowIds).forEach(function(row) {
                getRowGroupIds(row).forEach(function(id) {
                    rowSelected[id] = selectedRowIdsMap.hasOwnProperty(id);
                });
            });
            rowIds.forEach(function(id) {
                var key = String(id);
                if (!Object.prototype.hasOwnProperty.call(rowSelected, key)) {
                    rowSelected[key] = selectedRowIdsMap.hasOwnProperty(key);
                }
            });
            return {
                rowSelected: rowSelected,
                activeTokens: cloneActiveTokens(window.AppState && window.AppState.activeTokenSelections),
                focusedRowId: focusedRowId,
                lastClickedRowId: lastClickedRowId,
                bookmarks: window.getBookmarkIndices ? window.getBookmarkIndices() : ''
            };
        }
        function resolveCommittedDeletionSelections(rowIds) {
            var committed = {};
            committedSelectionRows().forEach(function(row) {
                row.row_ids.forEach(function(id) {
                    var key = String(id);
                    if (Object.prototype.hasOwnProperty.call(committed, key) && committed[key] !== row.selected) {
                        throw new Error('Ambiguous deletion selection identity');
                    }
                    committed[key] = row.selected;
                });
            });
            return rowIds.map(function(id) {
                var key = String(id);
                if (!Object.prototype.hasOwnProperty.call(committed, key)) {
                    throw new Error('Missing deletion selection identity');
                }
                return {rowId: key, selected: committed[key]};
            });
        }
        function resetDeletionSelection(action) {
            resolveCommittedDeletionSelections(action.rowIds).forEach(function(item) {
                if (item.selected) selectedRowIdsMap[item.rowId] = true;
                else delete selectedRowIdsMap[item.rowId];
            });
            syncSelectionsToCardsAndState();
        }
        function applyDeletionRowVisibility(rowIds, deleted) {
            findDeletionRows(rowIds).forEach(function(row) {
                if (deleted) {
                    row.setAttribute('data-deleted', 'true');
                    row.style.display = 'none';
                } else {
                    row.removeAttribute('data-deleted');
                    row.style.display = '';
                }
            });
        }
        function projectDeletionView() {
            updateRowStyles();
            updateBidirectionalHighlights();
        }
        function hasPendingDeletionRestore(action) {
            return historyValues(action).some(function(item) {
                var baseline = acknowledgedValues[deltaIdentity(item)];
                return !!(baseline && baseline.value === true && baseline.current === false);
            });
        }
        function restoreDeletionFocus(before, deferViewSave) {
            var state = window.AppState;
            var currentTokens = state ? state.activeTokenSelections : [];
            var nextTokens = cloneActiveTokens(before.activeTokens);
            var changed = activeTokensSignature(currentTokens) !== activeTokensSignature(nextTokens);
            if (state) state.activeTokenSelections = nextTokens;
            rebuildOrphanWordIdxsMap();
            if (changed && !deferViewSave) saveActiveTokenFocus();
            focusedRowId = before.focusedRowId;
            lastClickedRowId = before.lastClickedRowId;
            if (before.bookmarks && window.restoreBookmarksByIndices) {
                window.restoreBookmarksByIndices(before.bookmarks);
            }
        }
        function restoreDeletionSelection(action) {
            var before = action.beforeSelection;
            if (!before) return;
            Object.keys(before.rowSelected).forEach(function(id) {
                if (before.rowSelected[id]) selectedRowIdsMap[id] = true;
                else delete selectedRowIdsMap[id];
            });
            syncSelectionsToCardsAndState();
            restoreDeletionFocus(before, hasPendingDeletionRestore(action));
        }
        function applyDeleteAction(action) {
            resetDeletionSelection(action);
            applyDeletionRowVisibility(action.rowIds, true);
            clearTokenSelections();
            if (window.clearMVPBookmarks) window.clearMVPBookmarks();
            var nextFocus = findRemainingSelectedRowId();
            focusedRowId = nextFocus;
            lastClickedRowId = nextFocus;
            projectDeletionView();
        }
        /** @param {HistoryAction} action */
        function applyAction(action) {
            recordUserIntent(action, true, false);
            if (action.type === 'edit') {
                projectEditedValue(action, action.newValue);
            } else if (action.type === 'delete') {
                applyDeleteAction(action);
            }
        }

        /** @param {HistoryAction} action */
        function revertAction(action) {
            recordUserIntent(action, false, false);
            if (action.type === 'edit') {
                projectEditedValue(action, action.oldValue);
            } else if (action.type === 'delete') {
                applyDeletionRowVisibility(action.rowIds, false);
                restoreDeletionSelection(action);
                projectDeletionView();
            }
        }

        window.undo = function() {
            if (!workspaceCommandsReady()) return;
            if (historyIndex < 0) return;
            var action = historyStack[historyIndex];
            historyIndex--;
            revertAction(action);
            rebuildDeltas();
            if (window.triggerAutoSaveOnEdit) window.triggerAutoSaveOnEdit();
        };

        window.redo = function() {
            if (!workspaceCommandsReady()) return;
            if (historyIndex >= historyStack.length - 1) return;
            historyIndex++;
            var action = historyStack[historyIndex];
            applyAction(action);
            rebuildDeltas();
            if (window.triggerAutoSaveOnEdit) window.triggerAutoSaveOnEdit();
        };

        /** @param {Delta} delta */
        function deltaIdentity(delta) {
            if (delta.sentence_idx === '' || delta.token_order === '') return ['draft', delta.row_id, delta.column].join(':');
            var normLemma = delta.target_lemma ? String(delta.target_lemma).trim().toLowerCase() : '';
            if (normLemma) return [delta.sentence_idx, delta.token_order, normLemma, delta.column].join(':');
            return [delta.sentence_idx, delta.token_order, delta.column].join(':');
        }
        window.deltaIdentity = deltaIdentity;

        /** @param {HistoryAction} action */
        function historyValues(action) {
            if (action.type === 'edit') {
                var editItem = {row_id: action.rowId, token_order: action.tokenOrder,
                    sentence_idx: action.sentenceIdx, column: action.column, value: action.newValue, original: action.oldValue, element: action.cell};
                if (action.targetLemma) editItem.target_lemma = action.targetLemma;
                return [editItem];
            }
            return action.rowIds.map(function(id, index) {
                var delItem = {row_id: id, token_order: action.tokenOrders[index], sentence_idx: action.sentenceIndices[index],
                    column: '_delete', value: true, original: false,
                    element:  (document.querySelector('#lemma-table tr[data-row-id="' + id + '"]'))};
                var delLem = action.targetLemmas && action.targetLemmas[index];
                if (delLem) delItem.target_lemma = delLem;
                return delItem;
            });
        }

        function historyTargetMatches(row, target) {
            if (!(Number(target.sentence_idx) > 0) || target.token_order === '') {
                return String(row.getAttribute('data-row-id')) === String(target.row_id);
            }
            var identity = {sentence_idx: row.getAttribute('data-sentence-idx'), token_order: row.getAttribute('data-token-order')};
            if (row.hasAttribute('data-occurrence-targets')) identity = getLookupEditTarget(row);
            if (!identity || String(identity.sentence_idx) !== String(target.sentence_idx) ||
                String(identity.token_order) !== String(target.token_order)) return false;
            var targetLem = target.target_lemma ? String(target.target_lemma).trim().toLowerCase() : '';
            if (targetLem) {
                var rowLem = readRowTargetLemma(row).toLowerCase();
                if (rowLem && rowLem !== targetLem) return false;
            }
            return true;
        }
        window.historyTargetMatches = historyTargetMatches;

        function currentHistoryCell(target) {
            var rows = Array.prototype.filter.call(document.querySelectorAll('#lemma-table tr[data-row-id]'), function(row) {
                return historyTargetMatches(row, target);
            });
            if (rows.length !== 1) return null;
            return Array.prototype.filter.call(rows[0].querySelectorAll('td[data-col]'), function(cell) {
                return cell.getAttribute('data-col') === target.column;
            })[0] || null;
        }

        /** @param {HistoryAction} action @param {boolean} forward @param {boolean} newAction */
        function recordUserIntent(action, forward, newAction) {
            historyValues(action).forEach(function(value) {
                var key = deltaIdentity(value);
                var baseline = acknowledgedValues[key];
                if (!baseline) {
                    var descriptor = {row_id: value.row_id, token_order: value.token_order, sentence_idx: value.sentence_idx, column: value.column, value: value.value};
                    if (value.target_lemma) descriptor.target_lemma = value.target_lemma;
                    baseline = {value: value.original, current: value.original, delta: descriptor};
                    acknowledgedValues[key] = baseline;
                }
                if (newAction && baseline.current === baseline.value) baseline.value = value.original;
                baseline.current = forward ? value.value : value.original;
            });
        }

        /** @param {Delta[]} snapshot @param {SaveResponse|null|undefined} response */
        function acknowledgeFingerprint(response) {
            if (response && typeof response.fingerprint === 'string' && /^[a-f0-9]{40}$/.test(response.fingerprint)) {
                FINGERPRINT = response.fingerprint;
            }
        }
        function resolveCommittedColumnMeta(colName) {
            var low = String(colName || '').trim().toLowerCase();
            if (!low || low === 'deskselected' || low === '_delete') return null;
            var transCfg = String(getConfiguredTransColName() || 'WordDestination').trim().toLowerCase();
            var lemCfg = String(getConfiguredLemmaColName() || 'WordSource').trim().toLowerCase();
            var infCfg = String(getConfiguredInflectedColName() || 'WordSourceInflectedForm').trim().toLowerCase();
            if (low === transCfg || low === 'worddestination' || low === 'word_translation') {
                return { wordKey: 'translation', appKeys: ['trans', 'WordDestination', 'word_translation'], occKey: 'trans', colClass: 'col-translation', aliases: [getConfiguredTransColName(), 'WordDestination', 'word_translation'] };
            }
            if (low === lemCfg || low === 'wordsource' || low === 'lemma') {
                return { wordKey: 'lemma', appKeys: ['lemma', 'WordSource'], occKey: null, colClass: 'col-lemma', aliases: [getConfiguredLemmaColName(), 'WordSource', 'lemma'] };
            }
            if (low === infCfg || low === 'wordsourceinflectedform' || low === 'inflected') {
                return { wordKey: 'inflected', appKeys: ['inflected', 'WordSourceInflectedForm'], occKey: 'form', colClass: 'col-inflected', aliases: [getConfiguredInflectedColName(), 'WordSourceInflectedForm', 'inflected'] };
            }
            if (low === 'wordsourceipa' || low === 'wordsourceipaai' || low === 'ipa') {
                return { wordKey: 'ipa', appKeys: ['ipa', 'WordSourceIPA'], occKey: null, colClass: 'col-ipa', aliases: ['WordSourceIPA', 'WordSourceIpaAI', 'WordSourceIpa', 'ipa'] };
            }
            if (low === 'wordsourcemorphologyai' || low === 'wordsourcemorphology' || low === 'morphology' || low === 'morph') {
                return { wordKey: 'morphology', appKeys: ['morphology', 'morph', 'WordSourceMorphologyAI'], occKey: 'morph', colClass: 'col-morphology', aliases: ['WordSourceMorphologyAI', 'WordSourceMorphology', 'morphology'] };
            }
            if (low === 'wordsourcepos' || low === 'pos') {
                return { wordKey: 'pos', appKeys: ['pos', 'WordSourcePOS'], occKey: 'pos', colClass: 'col-pos', aliases: ['WordSourcePOS', 'pos'] };
            }
            if (low === 'wordsourcegender' || low === 'gender') {
                return { wordKey: 'gender', appKeys: ['gender', 'WordSourceGender'], occKey: null, colClass: 'col-gender', aliases: ['WordSourceGender', 'gender'] };
            }
            return null;
        }

        function clearWordPendingForField(word, wordKey) {
            if (!word) return;
            if (wordKey === 'translation') {
                word.is_pending = false;
                word.pending_provider = null;
            } else if (wordKey === 'ipa') {
                word.is_ipa_pending = false;
            } else if (wordKey === 'morphology') {
                word.is_morph_pending = false;
            }
        }

        function findOccurrenceVisualKeysForDelta(occObj, delta) {
            if (!occObj || typeof occObj !== 'object') return [];
            var keys = Object.keys(occObj);
            if (keys.length === 0) return [];
            var hasCoord = Number(delta.sentence_idx) > 0 && delta.token_order !== '' && delta.token_order !== undefined && delta.token_order !== null;
            if (!hasCoord) {
                return keys.length === 1 ? keys : [];
            }
            var targetSent = String(delta.sentence_idx);
            var targetTok = String(delta.token_order);
            var matched = [];
            for (var i = 0; i < keys.length; i++) {
                var vKey = keys[i];
                var tok = (typeof window.findTokenDataByVisualIdx === 'function') ? window.findTokenDataByVisualIdx(vKey) : null;
                if (!tok) {
                    var sp = document.querySelector('#source-container span.word[data-word-idx="' + vKey + '"]');
                    if (sp) {
                        tok = {
                            sentence_idx: sp.getAttribute('data-sentence-idx'),
                            token_order: sp.getAttribute('data-token-order')
                        };
                    }
                }
                if (tok && String(tok.sentence_idx) === targetSent && String(tok.token_order) === targetTok) {
                    matched.push(vKey);
                }
            }
            if (matched.length === 0 && keys.length === 1) return keys;
            return matched;
        }

        function updateOccurrenceObjectForDelta(occObj, meta, delta, val) {
            if (!occObj || !meta || !meta.occKey) return false;
            var vKeys = findOccurrenceVisualKeysForDelta(occObj, delta);
            var changed = false;
            for (var i = 0; i < vKeys.length; i++) {
                var entry = occObj[vKeys[i]];
                if (entry && typeof entry === 'object') {
                    entry[meta.occKey] = val;
                    changed = true;
                }
            }
            return changed;
        }

        function computeMergedOverviewField(word, meta, cards) {
            var vals = [];
            if (word.occurrence_data && meta.occKey) {
                var occKeys = Object.keys(word.occurrence_data).sort(function(a, b) { return parseInt(a, 10) - parseInt(b, 10); });
                for (var k = 0; k < occKeys.length; k++) {
                    var ov = word.occurrence_data[occKeys[k]];
                    var str = (ov && ov[meta.occKey] !== undefined && ov[meta.occKey] !== null) ? String(ov[meta.occKey]).trim() : '';
                    if (str && vals.indexOf(str) === -1) vals.push(str);
                }
            }
            if (vals.length === 0 && word.all_row_ids && word.all_row_ids.length > 0) {
                for (var a = 0; a < word.all_row_ids.length; a++) {
                    var subId = String(word.all_row_ids[a]);
                    var subRow = (window.AppState && window.AppState.rows) ? window.AppState.rows[subId] : null;
                    var subVal = '';
                    if (subRow) {
                        for (var ak = 0; ak < meta.appKeys.length; ak++) {
                            if (subRow[meta.appKeys[ak]] !== undefined && String(subRow[meta.appKeys[ak]]).trim() !== '') {
                                subVal = String(subRow[meta.appKeys[ak]]).trim();
                                break;
                            }
                        }
                    }
                    if (!subVal && cards) {
                        for (var c = 0; c < cards.length && !subVal; c++) {
                            if (Number(cards[c].sentence_idx) === 0 || !cards[c].words) continue;
                            for (var w = 0; w < cards[c].words.length; w++) {
                                if (String(cards[c].words[w].row_id) === subId && cards[c].words[w][meta.wordKey]) {
                                    subVal = String(cards[c].words[w][meta.wordKey]).trim();
                                    break;
                                }
                            }
                        }
                    }
                    if (subVal && vals.indexOf(subVal) === -1) vals.push(subVal);
                }
            }
            if (vals.length === 0) return null;
            return vals.join(meta.wordKey === 'morphology' ? '; ' : ', ');
        }

        function wordMatchesDeltaSentence(word, delta, normTargetLem) {
            var hasCoord = Number(delta.sentence_idx) > 0 && delta.token_order !== '' && delta.token_order !== undefined && delta.token_order !== null;
            if (hasCoord && Number(word.sentence_idx) > 0) {
                if (String(word.sentence_idx) !== String(delta.sentence_idx) || String(word.token_order) !== String(delta.token_order)) {
                    return false;
                }
                if (normTargetLem && word.lemma) {
                    var wLem = String(word.lemma).trim().toLowerCase();
                    if (wLem !== normTargetLem && String(word.row_id) !== String(delta.row_id)) return false;
                }
                return true;
            }
            return String(word.row_id) === String(delta.row_id);
        }

        function overviewWordMatchesDelta(word, matchedRowIds, delta, normTargetLem) {
            if (String(word.row_id) === String(delta.row_id)) {
                if (!normTargetLem || !word.lemma || String(word.lemma).trim().toLowerCase() === normTargetLem) return true;
            }
            if (word.all_row_ids && matchedRowIds.length > 0) {
                for (var i = 0; i < matchedRowIds.length; i++) {
                    if (word.all_row_ids.map(String).indexOf(matchedRowIds[i]) !== -1) {
                        if (!normTargetLem || !word.lemma || String(word.lemma).trim().toLowerCase() === normTargetLem) return true;
                    }
                }
            }
            if (word.occurrence_targets && Number(delta.sentence_idx) > 0 && delta.token_order !== '' && delta.token_order !== undefined && delta.token_order !== null) {
                for (var t = 0; t < word.occurrence_targets.length; t++) {
                    var tgt = word.occurrence_targets[t];
                    if (tgt && String(tgt.sentence_idx) === String(delta.sentence_idx) && String(tgt.token_order) === String(delta.token_order)) {
                        if (!normTargetLem || !word.lemma || String(word.lemma).trim().toLowerCase() === normTargetLem) return true;
                    }
                }
            }
            return false;
        }

        function syncCommittedDeltaToAppRows(matchedSentenceRowIds, delta, meta, val, knownLemma) {
            if (!window.AppState) return;
            if (!window.AppState.rows) window.AppState.rows = {};
            var idsToUpdate = matchedSentenceRowIds.slice();
            var rIdStr = (delta.row_id !== undefined && delta.row_id !== null && String(delta.row_id) !== '') ? String(delta.row_id) : null;
            if (idsToUpdate.length === 0 && rIdStr) {
                idsToUpdate.push(rIdStr);
            } else if (rIdStr && idsToUpdate.indexOf(rIdStr) === -1 && window.AppState.rows[rIdStr]) {
                var existing = window.AppState.rows[rIdStr];
                var sameCoord = !(Number(delta.sentence_idx) > 0) || !Number(existing.sentence_idx) ||
                    (String(existing.sentence_idx) === String(delta.sentence_idx) && String(existing.token_order) === String(delta.token_order));
                if (sameCoord) idsToUpdate.push(rIdStr);
            }
            var seedLem = (knownLemma !== undefined && knownLemma !== null && String(knownLemma).trim() !== '')
                ? String(knownLemma).trim()
                : (delta.target_lemma ? String(delta.target_lemma).trim() : '');
            for (var i = 0; i < idsToUpdate.length; i++) {
                var id = idsToUpdate[i];
                if (!window.AppState.rows[id]) {
                    window.AppState.rows[id] = {
                        row_id: id,
                        sentence_idx: delta.sentence_idx,
                        token_order: delta.token_order
                    };
                }
                if (seedLem && !window.AppState.rows[id].lemma) {
                    window.AppState.rows[id].lemma = seedLem;
                }
                for (var k = 0; k < meta.appKeys.length; k++) {
                    window.AppState.rows[id][meta.appKeys[k]] = val;
                }
            }
        }

        function trHasOccurrenceTarget(tr, sentenceIdx, tokenOrder) {
            var targetsAttr = tr ? tr.getAttribute('data-occurrence-targets') : null;
            if (!targetsAttr) return false;
            try {
                var parsed = JSON.parse(targetsAttr);
                if (!Array.isArray(parsed)) return false;
                for (var i = 0; i < parsed.length; i++) {
                    var t = parsed[i];
                    if (t && String(t.sentence_idx) === String(sentenceIdx) && String(t.token_order) === String(tokenOrder)) {
                        return true;
                    }
                }
            } catch (err) {
                console.error('[Occurrence] Failed to parse data-occurrence-targets:', err);
                return false;
            }
            return false;
        }

        function liveDomRowMatchesDelta(tr, delta) {
            if (!tr || !delta) return false;
            if (historyTargetMatches(tr, delta)) return true;
            var normTargetLem = delta.target_lemma ? String(delta.target_lemma).trim().toLowerCase() : '';
            if (normTargetLem) {
                var rowLem = readRowTargetLemma(tr).toLowerCase();
                if (rowLem && rowLem !== normTargetLem) return false;
            }
            var rIdStr = (delta.row_id !== undefined && delta.row_id !== null && String(delta.row_id) !== '') ? String(delta.row_id) : '';
            if (rIdStr && (String(tr.getAttribute('data-row-id')) === rIdStr || getRowGroupIds(tr).indexOf(rIdStr) !== -1)) {
                return true;
            }
            if (Number(delta.sentence_idx) > 0 && delta.token_order !== '' && delta.token_order !== undefined && delta.token_order !== null) {
                return trHasOccurrenceTarget(tr, delta.sentence_idx, delta.token_order);
            }
            return false;
        }

        function computeMergedValueFromOccObj(occObj, meta) {
            if (!occObj || !meta || !meta.occKey) return null;
            var keys = Object.keys(occObj).sort(function(a, b) { return parseInt(a, 10) - parseInt(b, 10); });
            var vals = [];
            for (var i = 0; i < keys.length; i++) {
                var ov = occObj[keys[i]];
                var s = (ov && ov[meta.occKey] !== undefined && ov[meta.occKey] !== null) ? String(ov[meta.occKey]).trim() : '';
                if (s && vals.indexOf(s) === -1) vals.push(s);
            }
            if (vals.length === 0) return null;
            return vals.join(meta.wordKey === 'morphology' ? '; ' : ', ');
        }

        function syncCommittedDeltaToLiveDom(delta, meta, val, overviewMergedVal) {
            var matchedCell = currentHistoryCell(delta);
            var rows = [];
            if (matchedCell && matchedCell.parentElement) {
                rows.push(matchedCell.parentElement);
            } else {
                var domRows = document.querySelectorAll('#lemma-table tbody tr[data-row-id]');
                for (var r = 0; r < domRows.length; r++) {
                    if (liveDomRowMatchesDelta(domRows[r], delta)) {
                        rows.push(domRows[r]);
                    }
                }
            }
            var touchedOccRow = false;
            for (var i = 0; i < rows.length; i++) {
                var tr = rows[i];
                var td = findSemanticCell(tr, meta.colClass, delta.column, meta.aliases);
                if (!td) continue;
                var cellDiv = td.querySelector('.scrollable-cell') || td;
                var hasOcc = tr.hasAttribute('data-occ');
                var origDisplayVal = val;
                if (hasOcc) {
                    touchedOccRow = true;
                    var occObj = null;
                    try {
                        occObj = JSON.parse(tr.getAttribute('data-occ') || 'null');
                        if (occObj && updateOccurrenceObjectForDelta(occObj, meta, delta, val)) {
                            tr.setAttribute('data-occ', JSON.stringify(occObj));
                        }
                    } catch (err) {
                        console.error('[Occurrence] Failed to sync committed edit into data-occ:', err);
                    }
                    if (overviewMergedVal !== null && overviewMergedVal !== undefined) {
                        origDisplayVal = overviewMergedVal;
                    } else if (occObj && meta.occKey) {
                        var mergedFromOcc = computeMergedValueFromOccObj(occObj, meta);
                        if (mergedFromOcc !== null) origDisplayVal = mergedFromOcc;
                    }
                } else if (tr.getAttribute('data-sentence-idx') === '0' && overviewMergedVal !== null && overviewMergedVal !== undefined) {
                    origDisplayVal = overviewMergedVal;
                }
                td.setAttribute('data-orig-html', escapeHtml(origDisplayVal));
                if (!td.classList.contains('editing') && !td.classList.contains('dirty')) {
                    cellDiv.textContent = origDisplayVal;
                }
                if (meta.colClass === 'col-lemma' && origDisplayVal) {
                    td.setAttribute('data-orig-text', origDisplayVal);
                }
                var tokOrd = tr.getAttribute('data-token-order') || delta.token_order || '';
                var origTip = '';
                if (meta.colClass === 'col-translation') {
                    origTip = formatTranslationCellTooltip(origDisplayVal, td.getAttribute('data-provenance'));
                } else if (meta.colClass === 'col-lemma') {
                    var curGen = readTrSemanticText(tr, 'col-gender', ['WordSourceGender']);
                    var curPos = readTrSemanticText(tr, 'col-pos', ['WordSourcePOS']);
                    var activeLang = (typeof getSessionLang === 'function' ? getSessionLang() : '') || (window.__CONFIG__ && window.__CONFIG__.language) || '';
                    origTip = formatLemmaTooltip(origDisplayVal, curGen, activeLang, curPos);
                } else if (meta.colClass === 'col-inflected') {
                    var lemVal = readTrSemanticText(tr, 'col-lemma', ['WordSource']);
                    origTip = formatInflectedTooltip((window.AppState ? window.AppState.sourceText : '') || '', origDisplayVal, tokOrd, lemVal);
                } else if (meta.colClass === 'col-pos') {
                    origTip = formatPosTooltip(origDisplayVal);
                } else {
                    origTip = origDisplayVal;
                }
                if (origTip) {
                    td.setAttribute('data-orig-title', String(origTip));
                    if (cellDiv !== td) cellDiv.setAttribute('data-orig-title', String(origTip));
                } else {
                    td.removeAttribute('data-orig-title');
                    if (cellDiv !== td) cellDiv.removeAttribute('data-orig-title');
                }
                applyEditableCellTooltip(tr, td, cellDiv, delta.column, origDisplayVal, tokOrd);
                if (!td.classList.contains('editing') && !td.classList.contains('dirty') &&
                    (meta.colClass === 'col-ipa' || meta.colClass === 'col-morphology' || meta.colClass === 'col-pos' || meta.colClass === 'col-gender')) {
                    setCellTooltipPair(td, cellDiv, origTip);
                }
            }
            return touchedOccRow;
        }

        function syncCommittedDeltaToModels(delta) {
            var meta = resolveCommittedColumnMeta(delta.column);
            if (!meta) return false;
            var val = (delta.value !== undefined && delta.value !== null) ? String(delta.value) : '';
            var normTargetLem = delta.target_lemma ? String(delta.target_lemma).trim().toLowerCase() : '';
            var cards = getCardModels() || [];
            var matchedSentenceRowIds = [];
            var matchedLemma = delta.target_lemma ? String(delta.target_lemma).trim() : '';
            for (var c = 0; c < cards.length; c++) {
                var card = cards[c];
                if (!card || !card.words || Number(card.sentence_idx) === 0) continue;
                for (var w = 0; w < card.words.length; w++) {
                    var word = card.words[w];
                    if (!wordMatchesDeltaSentence(word, delta, normTargetLem)) continue;
                    word[meta.wordKey] = val;
                    clearWordPendingForField(word, meta.wordKey);
                    if (word.occurrence_data) updateOccurrenceObjectForDelta(word.occurrence_data, meta, delta, val);
                    word.row_html = null;
                    if (!matchedLemma && word.lemma) matchedLemma = String(word.lemma).trim();
                    if (word.row_id !== undefined && word.row_id !== null) {
                        var wIdStr = String(word.row_id);
                        if (matchedSentenceRowIds.indexOf(wIdStr) === -1) matchedSentenceRowIds.push(wIdStr);
                    }
                }
            }
            syncCommittedDeltaToAppRows(matchedSentenceRowIds, delta, meta, val, matchedLemma);

            var overviewMergedVal = null;
            for (var oc = 0; oc < cards.length; oc++) {
                var ovCard = cards[oc];
                if (!ovCard || !ovCard.words || Number(ovCard.sentence_idx) !== 0) continue;
                for (var ow = 0; ow < ovCard.words.length; ow++) {
                    var ovWord = ovCard.words[ow];
                    if (!overviewWordMatchesDelta(ovWord, matchedSentenceRowIds, delta, normTargetLem)) continue;
                    if (ovWord.occurrence_data) updateOccurrenceObjectForDelta(ovWord.occurrence_data, meta, delta, val);
                    var isMerged = Boolean((ovWord.all_row_ids && ovWord.all_row_ids.length > 1) || (ovWord.occurrence_targets && ovWord.occurrence_targets.length > 1));
                    var nextOvVal = val;
                    if (isMerged && meta.occKey) {
                        var computed = computeMergedOverviewField(ovWord, meta, cards);
                        if (computed !== null) nextOvVal = computed;
                    }
                    ovWord[meta.wordKey] = nextOvVal;
                    clearWordPendingForField(ovWord, meta.wordKey);
                    ovWord.row_html = null;
                    overviewMergedVal = nextOvVal;
                }
            }
            return syncCommittedDeltaToLiveDom(delta, meta, val, overviewMergedVal);
        }

        function acknowledgeValues(snapshot, response, receiptId) {
            acknowledgeFingerprint(response);
            var lemColLower = String(getConfiguredLemmaColName() || 'WordSource').trim().toLowerCase();
            var touchedOccRow = false;
            snapshot.forEach(function(delta) {
                if (delta.column !== 'DeskSelected') {
                    var ackEntry = acknowledgedValues[deltaIdentity(delta)];
                    if (ackEntry) ackEntry.value = delta.value;
                    if (delta.column !== '_delete') {
                        if (syncCommittedDeltaToModels(delta)) touchedOccRow = true;
                    }
                    var colLow = String(delta.column || '').trim().toLowerCase();
                    if (colLow === 'wordsource' || colLow === lemColLower) {
                        var committedLem = String(delta.value || '').trim();
                        var trEl = document.querySelector('#lemma-table tbody tr[data-row-id="' + delta.row_id + '"]');
                        var lemTd = trEl ? findSemanticCell(trEl, 'col-lemma', getConfiguredLemmaColName(), ['WordSource', 'lemma']) : null;
                        if (lemTd && committedLem) lemTd.setAttribute('data-orig-text', committedLem);
                        historyStack.forEach(function(act) {
                            if (act && act.type === 'edit' && Number(act.rowId) === Number(delta.row_id)) act.targetLemma = committedLem;
                        });
                    }
                }
            });
            var restored = (response && response.deleted_rows) || [];
            restored.forEach(function(item) {
                var itemLookup = item;
                if (!item.target_lemma && item.restore && item.restore.length === 1 && item.restore[0].lemma) {
                    itemLookup = Object.assign({}, item, {target_lemma: item.restore[0].lemma});
                }
                var key = deltaIdentity(itemLookup);
                if (!acknowledgedValues[key] && itemLookup !== item) key = deltaIdentity(item);
                if (!acknowledgedValues[key]) return;
                var descriptor = acknowledgedValues[key].delta;
                delete descriptor.restore_receipt;
                delete descriptor.restore;
                if (receiptId && item.value) descriptor.restore_receipt = receiptId;
                else descriptor.restore = item.restore;
            });
            acknowledgeSelections(snapshot);
            rebuildDeltas();
            if (touchedOccRow && typeof applyOccurrenceView === 'function') {
                applyOccurrenceView();
            }
            if (snapshot.some(function(d) { return d.column === '_delete' && !d.value; }) &&
                window.AppState && window.AppState.activeTokenSelections && window.AppState.activeTokenSelections.length > 0) {
                saveActiveTokenFocus();
            }
        }

        /** @param {Delta} delta */
        function markDirtyDelta(delta) {
            if (delta.column === '_delete') return;
            var cell = currentHistoryCell(delta);
            if (cell) cell.classList.add('dirty');
        }

        function notifyDirtyState() {
            if (window.ahkCall) {
                try { window.ahkCall('dirty', (unresolvedDeletionSave || deltas.length > 0) ? 'true' : 'false'); }
                catch (err) { console.error('[Save] Native dirty-state notification failed', err); }
            }
            updateToolbarState();
        }

        function rebuildDeltas() {
            deltas = [];
            Array.prototype.forEach.call( (document.querySelectorAll('#lemma-table td.dirty')), function(cell) {
                cell.classList.remove('dirty');
            });
            Object.keys(acknowledgedValues).forEach(function(key) {
                var baseline = acknowledgedValues[key];
                if (baseline.current !== baseline.value) deltas.push(Object.assign({}, baseline.delta, {value: baseline.current}));
            });
            deltas.forEach(markDirtyDelta);
            notifyDirtyState();
        }

        window.getDeltas = function() {
            var mergedDeltas = [];
            for (var i = 0; i < deltas.length; i++) {
                mergedDeltas.push(deltas[i]);
            }
            if (hasHighlightCol) {
                if (window.WorkspaceTabs && typeof window.WorkspaceTabs.getCards === 'function') {
                    var wCards = window.WorkspaceTabs.getCards();
                    if (wCards && wCards.length > 0) {
                        var activeC = (typeof window.WorkspaceTabs.getActiveCard === 'function') ? window.WorkspaceTabs.getActiveCard() : null;
                        if (activeC) {
                            activeC.selected_ids = [];
                            for (var sk in selectedRowIdsMap) {
                                if (selectedRowIdsMap.hasOwnProperty(sk)) activeC.selected_ids.push(sk);
                            }
                        }
                        var seenWordDeltas = {};
                        for (var c = 0; c < wCards.length; c++) {
                            var card = wCards[c];
                            var isOvCard = Number(card.sentence_idx) === 0;
                            var curSelMap = {};
                            if (card.selected_ids) {
                                for (var s = 0; s < card.selected_ids.length; s++) curSelMap[String(card.selected_ids[s])] = true;
                            }
                            if (card.words) {
                                for (var w = 0; w < card.words.length; w++) {
                                    var cw = card.words[w];
                                    var rIdStr = String(cw.row_id);
                                    var isCur = curSelMap.hasOwnProperty(rIdStr);
                                    var isInit = (cw.selected === '1' || cw.selected === 1);
                                    var sIdxVal = (cw.sentence_idx !== undefined && cw.sentence_idx !== null && String(cw.sentence_idx) !== '') ? parseInt(String(cw.sentence_idx), 10) : (card.sentence_idx !== undefined ? card.sentence_idx : 1);
                                    var tOrdVal = (cw.token_order !== undefined && cw.token_order !== null && String(cw.token_order) !== '') ? parseInt(String(cw.token_order), 10) : parseInt(String(rIdStr), 10);
                                    var targets = cw.occurrence_targets || [{sentence_idx: (sIdxVal > 0 ? sIdxVal : 1), token_order: tOrdVal}];
                                    targets.forEach(function(target) {
                                        var targetLemma = String((target && target.target_lemma) || cw.lemma || '').trim();
                                        var deltaKey = (isOvCard ? 'ov:' : 'occ:') + target.sentence_idx + '_' + target.token_order + '_' + targetLemma.toLowerCase();
                                        if (isCur === isInit || seenWordDeltas[deltaKey]) return;
                                        seenWordDeltas[deltaKey] = true;
                                        var deltaObj = {
                                            row_id: parseInt(String(rIdStr), 10),
                                            token_order: Number(target.token_order),
                                            sentence_idx: isOvCard ? 0 : Number(target.sentence_idx),
                                            column: 'DeskSelected',
                                            value: isCur ? '1' : ''
                                        };
                                        if (targetLemma) deltaObj.target_lemma = targetLemma;
                                        if (isOvCard) {
                                            deltaObj.overview = true;
                                            deltaObj.target_sentence_idx = Number(target.sentence_idx);
                                        }
                                        mergedDeltas.push(deltaObj);
                                    });
                                }
                            }
                        }
                        return JSON.stringify(mergedDeltas);
                    }
                }
                var seenTableDeltas = {};
                for (var i = 0; i < tableRows.length; i++) {
                    var row = tableRows[i];
                    var rowIdStr = String(row.getAttribute('data-row-id'));
                    var tOrdStr = row.getAttribute('data-token-order');
                    var tOrdVal = (tOrdStr !== null && tOrdStr !== '') ? parseInt(String(tOrdStr), 10) : parseInt(String(rowIdStr), 10);
                    var sIdxStr = row.getAttribute('data-sentence-idx');
                    var sIdxVal = (sIdxStr !== null && sIdxStr !== '') ? parseInt(String(sIdxStr), 10) : 1;
                    var currentlySelected = selectedRowIdsMap.hasOwnProperty(rowIdStr);
                    var initiallySelected = initialHighlights[rowIdStr] || false;
                    if (currentlySelected !== initiallySelected) {
                        var rowTargets;
                        if (row.hasAttribute('data-occurrence-targets')) {
                            try {
                                rowTargets = getLookupRowTargets(row);
                            } catch (err) {
                                window.showToast('Selection unavailable: missing occurrence identity', 'error');
                                continue;
                            }
                            if (!rowTargets.length) {
                                window.showToast('Selection unavailable: missing occurrence identity', 'error');
                                continue;
                            }
                        } else {
                            if (isLookupMode() && (!/^[0-9]+$/.test(sIdxStr || '') || Number(sIdxStr) < 1 || !/^[0-9]+$/.test(tOrdStr || ''))) {
                                window.showToast('Selection unavailable: missing occurrence identity', 'error');
                                continue;
                            }
                            rowTargets = [{sentence_idx: sIdxVal, token_order: tOrdVal}];
                        }
                        var rowTargetLemma = readRowTargetLemma(row);
                        rowTargets.forEach(function(target) {
                            var targetLemma = String((target && target.target_lemma) || rowTargetLemma || '').trim();
                            var deltaKey = target.sentence_idx + '_' + target.token_order + '_' + targetLemma.toLowerCase();
                            if (seenTableDeltas[deltaKey]) return;
                            seenTableDeltas[deltaKey] = true;
                            var rowDelta = {
                                row_id: parseInt(String(rowIdStr), 10),
                                token_order: Number(target.token_order),
                                sentence_idx: Number(target.sentence_idx),
                                column: 'DeskSelected',
                                value: currentlySelected ? '1' : ''
                            };
                            if (targetLemma) rowDelta.target_lemma = targetLemma;
                            mergedDeltas.push(rowDelta);
                        });
                    }
                }
            }
            return JSON.stringify(mergedDeltas);
        };

        window.clearDirty = function() {
            acknowledgedValues = {};
            historyStack = [];
            historyIndex = -1;
            deltas = [];
            if (hasHighlightCol) {
                if (window.WorkspaceTabs && typeof window.WorkspaceTabs.getCards === 'function') {
                    var wCards = window.WorkspaceTabs.getCards();
                    if (wCards && wCards.length > 0) {
                        var activeC = (typeof window.WorkspaceTabs.getActiveCard === 'function') ? window.WorkspaceTabs.getActiveCard() : null;
                        if (activeC) {
                            activeC.selected_ids = [];
                            for (var sk in selectedRowIdsMap) {
                                if (selectedRowIdsMap.hasOwnProperty(sk)) activeC.selected_ids.push(sk);
                            }
                        }
                        for (var c = 0; c < wCards.length; c++) {
                            var card = wCards[c];
                            var curSelMap = {};
                            if (card.selected_ids) {
                                for (var s = 0; s < card.selected_ids.length; s++) curSelMap[String(card.selected_ids[s])] = true;
                            }
                            if (card.words) {
                                for (var w = 0; w < card.words.length; w++) {
                                    var cw = card.words[w];
                                    var isCur = curSelMap.hasOwnProperty(String(cw.row_id));
                                    cw.selected = isCur ? '1' : '0';
                                }
                            }
                        }
                    }
                }
                for (var i = 0; i < tableRows.length; i++) {
                    var row = tableRows[i];
                    var rowIdStr = String(row.getAttribute('data-row-id'));
                    initialHighlights[rowIdStr] = selectedRowIdsMap.hasOwnProperty(rowIdStr);
                }
            }
            var tds = document.getElementsByTagName('td');
            for (var k = 0; k < tds.length; k++) {
                tds[k].classList.remove('dirty');
                tds[k].removeAttribute('data-orig-text');
            }
            if (window.ahkCall) {
                try {
                    window.ahkCall('dirty', 'false');
                } catch(e) {
                    // Non-fatal: AHK host bridge may be absent or disconnected.
                    console.debug("[AHK] Host clearDirty notification failed:", e);
                }
            }
            if (typeof updateToolbarState === 'function') updateToolbarState();
        };

        window.isDirty = function() {
            if (nativeSaveSnapshot || unresolvedDeletionSave) return true;
            if (saveState && (saveState.phase === 'reconciling' || saveState.phase === 'reconcile_failed')) return true;
            return JSON.parse(window.getDeltas()).length > 0;
        };

        window.editFocusedCell = function() {
            var cellToEdit = null;
            if (lastHoveredCell && lastHoveredCell.parentElement) {
                var rId = parseInt(String(lastHoveredCell.parentElement.getAttribute('data-row-id')));
                if (rId === focusedRowId) {
                    cellToEdit = lastHoveredCell;
                }
            }
            if (!cellToEdit && lastClickedCell && lastClickedCell.parentElement) {
                var rId = parseInt(String(lastClickedCell.parentElement.getAttribute('data-row-id')));
                if (rId === focusedRowId) {
                    cellToEdit = lastClickedCell;
                }
            }
            if (!cellToEdit && focusedRowId !== null) {
                for (var k = 0; k < tableRows.length; k++) {
                    if (tableRows[k].getAttribute('data-row-id') === String(focusedRowId)) {
                        var tds = tableRows[k].getElementsByTagName('td');
                        for (var j = 0; j < tds.length; j++) {
                            if (tds[j].classList.contains('editable')) {
                                cellToEdit = tds[j];
                                break;
                            }
                        }
                        break;
                    }
                }
            }
            if (cellToEdit) {
                makeEditable(cellToEdit);
            }
            if (window.forceRepaint) window.forceRepaint();
        };

        window.selectAllInActiveEdit = function() {
            var el = (document.activeElement);
            if (el && el.tagName === 'INPUT') {
                el.select();
            }
        };

        window.selectAllRows = function() {
            if (!workspaceCommandsReady()) return;
            if (typeof tableRows === 'undefined' || !tableRows || tableRows.length === 0) {
                var lt = document.getElementById('lemma-table');
                if (lt) {
                    var trs = (lt.querySelectorAll('tbody tr[data-row-id]'));
                    var fresh = [];
                    for (var r = 0; r < trs.length; r++) fresh.push(trs[r]);
                    tableRows = fresh;
                }
            }
            if (typeof tableRows !== 'undefined' && tableRows.length > 0) {
                var firstSelectedRowId = null;
                for (var i = 0; i < tableRows.length; i++) {
                    var tr = tableRows[i];
                    if (tr.getAttribute('data-deleted') === 'true') continue;
                    var groupIds = getRowGroupIds(tr);
                    for (var g = 0; g < groupIds.length; g++) {
                        selectedRowIdsMap[groupIds[g]] = true;
                    }
                    if (firstSelectedRowId === null) {
                        var parsedId = parseInt(String(tr.getAttribute('data-row-id')), 10);
                        if (!isNaN(parsedId)) firstSelectedRowId = parsedId;
                    }
                }
                if (clearActiveCardTokenSelections() && typeof saveActiveTokenFocus === 'function') {
                    saveActiveTokenFocus();
                }
                syncSelectionsToCardsAndState();
                var nextRowFocus = findSelectedRowIdById(focusedRowId);
                if (nextRowFocus === null) nextRowFocus = firstSelectedRowId;
                lastClickedRowId = nextRowFocus;
                focusedRowId = nextRowFocus;
                hasInteractiveFocus = nextRowFocus !== null;
                updateRowStyles();
                updateBidirectionalHighlights();
                if (typeof notifyAHKSelection !== 'undefined') {
                    notifyAHKSelection();
                }
            }
        };

        window.copySelection = function() {
            try {
                document.execCommand('copy');
            } catch(e) {
                // Non-fatal: deprecated clipboard execCommand may be blocked by browser permissions.
                console.debug("[Clipboard] execCommand copy unavailable:", e);
            }
        };

        function updateToolbarState() {
            var saveBtn = (document.getElementById('kw-btn-save'));
            var hasNative = !!(window.ahkCall && (document.documentMode || typeof fetch === 'undefined'));
            if (saveBtn) {
                if (isServerDisabled() && !hasNative) {
                    saveBtn.disabled = true;
                    saveBtn.title = 'Server interaction is disabled in configuration';
                } else {
                    saveBtn.disabled = isSavePending() || typeof window.isDirty !== 'function' || !window.isDirty();
                }
            }
            if (isServerDisabled()) {
                var btnRetext = document.getElementById('kw-btn-retext');
                if (btnRetext) {
                    btnRetext.disabled = true;
                    btnRetext.title = 'Server interaction is disabled in configuration';
                }
                var btnReword = document.getElementById('kw-btn-reword');
                if (btnReword) {
                    btnReword.disabled = true;
                    btnReword.title = 'Server interaction is disabled in configuration';
                }
                var btnAnki = document.getElementById('kw-btn-anki');
                if (btnAnki) {
                    btnAnki.disabled = true;
                    btnAnki.title = 'Server interaction is disabled in configuration';
                }
                var btnExport = document.getElementById('kw-btn-export');
                if (btnExport) {
                    btnExport.disabled = true;
                    btnExport.title = 'Server interaction is disabled in configuration';
                }
                var btnUpdate = document.getElementById('kw-btn-update') || document.getElementById('btn-update-all');
                if (btnUpdate) {
                    btnUpdate.disabled = true;
                    btnUpdate.title = 'Server interaction is disabled in configuration';
                }
            }
        }
        window.updateToolbarState = updateToolbarState;

        function isSavePending() {
            return !!(nativeSaveSnapshot || (saveState && saveState.promise));
        }

        /** @param {HTMLButtonElement|null} btn @param {boolean} isLoading @param {string} loadingText @param {string} defaultText */
        function setButtonLoading(btn, isLoading, loadingText, defaultText) {
            if (typeof btn === 'string') {
                btn = (document.getElementById(btn));
            }
            if (!btn) return;
            if (isLoading) {
                if (!btn.hasAttribute('data-default-text')) {
                    btn.setAttribute('data-default-text', String(defaultText || btn.textContent || btn.innerText || ""));
                }
                btn.disabled = true;
                btn.textContent = loadingText || "Loading...";
                if (btn._recoveryTimer) {
                    clearTimeout(btn._recoveryTimer);
                }
                if (btn.id === 'kw-btn-update' || btn.id === 'kw-btn-retext' || btn.id === 'kw-btn-export') return;
                btn._recoveryTimer = setTimeout(function() {
                    if (btn.id === 'kw-btn-save' && isSavePending()) {
                        btn._recoveryTimer = null;
                        window.showToast('Save is still pending acknowledgment.', 'warning');
                        return;
                    }
                    btn.disabled = false;
                    var original = btn.getAttribute('data-default-text') || defaultText;
                    if (original) {
                        btn.textContent = original;
                    }
                    if (btn.id === 'kw-btn-save') {
                        updateToolbarState();
                    }
                    btn._recoveryTimer = null;
                    if (typeof window.showToast === 'function') {
                        window.showToast("Action timed out. Restored toolbar controls.", "warning");
                    }
                }, 25000);
            } else {
                if (btn._recoveryTimer) {
                    clearTimeout(btn._recoveryTimer);
                    btn._recoveryTimer = null;
                }
                btn.disabled = false;
                var original = btn.getAttribute('data-default-text') || defaultText;
                if (original) {
                    btn.textContent = original;
                }
                if (btn.id === 'kw-btn-save') {
                    updateToolbarState();
                }
            }
        }
        window.setButtonLoading = setButtonLoading;

        /** @param {ErrorResponse|Error|string|null|undefined} value @param {string=} fallback */
        function formatErrorWithTrace(value,fallback) {
            return window.RewordOperation.error(value,[getApiToken()],fallback);
        }
        window.formatErrorWithTrace = formatErrorWithTrace;

        window.showToast = function(msg, type, durationMs, onClick) {
            type = type || 'info';
            durationMs = durationMs || 3000;
            msg = window.RewordOperation.safeText(msg,[getApiToken()],600);
            var container = document.getElementById('kw-toast-container');
            if (!container && document.body) {
                container = document.createElement('div');
                container.id = 'kw-toast-container';
                container.className = 'kw-toast-container';
                container.setAttribute('data-testid', 'kw-toast-container');
                container.setAttribute('role', 'region');
                container.setAttribute('aria-label', 'Action notifications');
                document.body.appendChild(container);
            }
            if (!container) return;
            var toast = document.createElement('div');
            toast.className = 'kw-toast kw-toast-' + type;
            toast.setAttribute('data-testid', 'kw-toast');
            toast.setAttribute('data-toast-type', String(type));
            toast.setAttribute('role', 'button');
            toast.setAttribute('tabindex', '0');
            toast.setAttribute('aria-label', (typeof onClick === 'function' ? 'Activate notification: ' : 'Dismiss notification: ') + msg);

            var icon = 'i';
            if (type === 'success') icon = '✓';
            else if (type === 'warning') icon = '!';
            else if (type === 'error') icon = '✕';

            toast.innerHTML = '<span class="kw-toast-icon">' + icon + '</span><span class="kw-toast-msg" role="status">' + escapeHtml(msg) + '</span>';

            function dismiss() {
                if (toast.classList.contains('kw-toast-hiding')) return;
                toast.classList.add('kw-toast-hiding');
                setTimeout(function() {
                    if (toast.parentNode) toast.parentNode.removeChild(toast);
                }, 250);
            }

            if (typeof onClick === 'function') {
                toast.onclick = function(e) {
                    onClick(e);
                    dismiss();
                };
            } else {
                toast.onclick = dismiss;
            }
            toast.onkeydown = function(event) {
                if (event.key !== 'Enter' && event.key !== ' ') return;
                event.preventDefault();
                toast.click();
            };
            container.appendChild(toast);
            requestAnimationFrame(function() { toast.classList.add('visible'); });
            setTimeout(dismiss, durationMs);
        };

        var actionFeedback = Object.create(null);
        function recordActionFeedback(action,state) {
            actionFeedback[action] = {session:getSessionZid(),state:state};
            if (window.projectRewordTitle) window.projectRewordTitle();
        }
        function currentActionFeedback() {
            var states = Object.create(null);
            Object.keys(actionFeedback).forEach(function(action) {
                if (actionFeedback[action].session === getSessionZid()) states[action] = actionFeedback[action].state;
            });
            return states;
        }
        function dismissActionFeedback(action,id) {
            var el = document.getElementById(id);
            if (el) el.hidden = true;
            delete actionFeedback[action];
            if (window.projectRewordTitle) window.projectRewordTitle();
        }
        var rewordBaseTitle = document.title;
        var rewordOperation = window.RewordOperation.create({
            session: getSessionZid,
            project: function() { window.projectRewordTitle(); },
            notify: function(message, type) { window.showToast(message, type); },
            error: function(error) { return window.RewordOperation.error(error, [getApiToken()]); },
            apply: function(response) {
                if (!response.payload || !response.payload.rows) throw new Error('Missing committed Re-word rows');
                window.receiveUpdate(response.payload);
            }
        });
        window.projectRewordTitle = function(base) {
            if (base !== undefined) rewordBaseTitle = base;
            if (window.WorkspacePresentation && window.WorkspacePresentation.unknownIdentity()) return;
            var state = rewordOperation.snapshot();
            projectRewordButton(state);
            projectRewordStatus(state);
            var primary = window.RewordOperation.title(rewordBaseTitle,state);
            var title = window.ActionFeedback.title(rewordBaseTitle,primary,currentActionFeedback());
            if (document.title !== title) document.title = title;
        };
        function projectRewordButton(state) {
            var button = document.getElementById('kw-btn-reword');
            var busy = window.RewordOperation.busy(state);
            if (button) {
                button.disabled = busy || isServerDisabled() || !!(window.__CONFIG__ && window.__CONFIG__.read_only_preview);
                var label = busy ? 'Rewording...' : 'Re-word';
                if (button.textContent !== label) button.textContent = label;
            }
        }
        function projectRewordStatus(state) {
            var status = document.getElementById('kw-reword-status');
            var message = document.getElementById('kw-reword-message');
            if (status) status.hidden = ['failed', 'uncertain', 'skipped'].indexOf(state.phase) === -1;
            if (message && message.textContent !== state.message) message.textContent = state.message;
        }
        var rewordDismiss = document.getElementById('kw-reword-dismiss');
        if (rewordDismiss) rewordDismiss.onclick = rewordOperation.dismiss;
        var rewordRefresh = document.getElementById('kw-reword-refresh');
        if (rewordRefresh) rewordRefresh.onclick = function() {
            var origin = getSessionZid();
            return readSessionStatus(origin, {method: 'GET', committed: true}).then(function(response) {
                if (getSessionZid() !== origin) return;
                var payload = response.data && response.data.data ? response.data.data : response.data;
                if (!response.ok || !payload || !payload.rows) throw new Error('Committed view is unavailable');
                window.receiveUpdate(payload);
                window.showToast('View refreshed. Review Re-word status before retrying.', 'info');
            }).catch(function(error) {
                if (getSessionZid() !== origin) return;
                window.showToast('View refresh failed: ' + window.RewordOperation.error(error, [getApiToken()]), 'error');
            });
        };

        function getDeliveryMode() {
            var el = document.getElementById('delivery-mode');
            if (el) {
                var t = (el.textContent || el.innerText || '').trim();
                if (t) return t.toLowerCase();
            }
            if (window.AppState && window.AppState.deliveryMode) return String(window.AppState.deliveryMode).toLowerCase();
            if (window.AppState && window.AppState.bootstrap && window.AppState.bootstrap.delivery_mode) return String(window.AppState.bootstrap.delivery_mode).toLowerCase();
            var bootEl = document.getElementById('kardenwort-bootstrap');
            if (bootEl) {
                try {
                    var b = JSON.parse(bootEl.textContent || '{}');
                    if (b && b.delivery_mode) return String(b.delivery_mode).toLowerCase();
                } catch(e) {
                    console.error('[getDeliveryMode] Malformed bootstrap JSON:', e);
                }
            }
            var legacyEl = document.getElementById('web-tab-mode');
            if (legacyEl) {
                var lt = (legacyEl.textContent || legacyEl.innerText || '').trim().toLowerCase();
                if (lt === 'tabs') return 'multi_window';
                if (lt === 'container') return 'container';
            }
            return 'container';
        }

        function getSessionZid() {
            var delMode = getDeliveryMode();
            if (delMode !== 'container') {
                if (window.WorkspaceTabs && typeof window.WorkspaceTabs.getActiveCard === 'function') {
                    var c = window.WorkspaceTabs.getActiveCard();
                    if (c && c.zid) return c.zid;
                }
            }
            var el = document.getElementById('session-zid');
            var zidVal = el ? (el.textContent || el.innerText || "").trim() : "";
            if (!zidVal) {
                try {
                    var urlParams = new URLSearchParams(window.location.search);
                    zidVal = urlParams.get('zid') || urlParams.get('session_zid') || "";
                } catch(e) {
                    // Non-fatal: URLSearchParams may be unavailable in restricted/legacy WebView contexts; DOM fallbacks follow.
                    console.debug("[URL] Query parameter probe unavailable:", e);
                }
            }
            if (!zidVal && SESSION_ZID) {
                zidVal = SESSION_ZID;
            }
            if (!zidVal && window.AppState) {
                if (window.AppState.bootstrap && window.AppState.bootstrap.session_data && (window.AppState.bootstrap.session_data.session_zid || window.AppState.bootstrap.session_data.zid)) {
                    zidVal = window.AppState.bootstrap.session_data.session_zid || window.AppState.bootstrap.session_data.zid || '';
                } else if (window.AppState.session_data && (window.AppState.session_data.session_zid || window.AppState.session_data.zid)) {
                    zidVal = window.AppState.session_data.session_zid || window.AppState.session_data.zid || '';
                } else if (window.AppState.session_zid || window.AppState.zid) {
                    zidVal = window.AppState.session_zid || window.AppState.zid || '';
                }
            }
            if (!zidVal) {
                if (window.WorkspaceTabs && typeof window.WorkspaceTabs.getActiveCard === 'function') {
                    var c = window.WorkspaceTabs.getActiveCard();
                    if (c && c.zid) return c.zid;
                }
            }
            if (!zidVal && document.body) zidVal = document.body.getAttribute('data-zid') || '';
            return zidVal;
        }

        function getSessionLang() {
            if (window.AppState && window.AppState.bootstrap && (window.AppState.bootstrap.language || window.AppState.bootstrap.lang)) {
                return window.AppState.bootstrap.language || window.AppState.bootstrap.lang;
            }
            if (window.AppState && window.AppState.language) return window.AppState.language;
            if (typeof LANGUAGE !== 'undefined' && LANGUAGE) return LANGUAGE;
            var el = document.getElementById('session-lang');
            var l = el ? (el.textContent || el.innerText || "").trim() : "";
            if (l) return l;
            return "";
        }
        window.getSessionZid = getSessionZid;
        window.getSessionLang = getSessionLang;

        function getSessionTargetLang() {
            if (window.AppState && window.AppState.bootstrap && (window.AppState.bootstrap.target_language || window.AppState.bootstrap.target_lang)) {
                return window.AppState.bootstrap.target_language || window.AppState.bootstrap.target_lang;
            }
            if (window.AppState && (window.AppState.target_lang || window.AppState.target_language)) {
                return window.AppState.target_lang || window.AppState.target_language;
            }
            if (typeof TARGET_LANG !== 'undefined' && TARGET_LANG) return TARGET_LANG;
            var el = document.getElementById('session-target-lang');
            var l = el ? (el.textContent || el.innerText || "").trim() : "";
            if (l) return l;
            return "";
        }
        window.getSessionTargetLang = getSessionTargetLang;

        function hasHttpServerUrl() {
            var url = String(SERVER_URL || '');
            return url.indexOf('http://') === 0 || url.indexOf('https://') === 0;
        }

        function hasConnectedTransport() {
            if (location.protocol === 'http:' || location.protocol === 'https:') {
                return true;
            }
            return Boolean(getApiToken() && hasHttpServerUrl() && (SERVER_ENABLED || window.API_TOKEN));
        }

        function rowRetryPayload(sessionZid, rowId, row) {
            var targets = getLookupRowTargets(row);
            if (targets.length) return {session_zid: sessionZid, language: getSessionLang(),
                target_lang: getSessionTargetLang(), target_coordinates: targets};
            if (SESSION_ZID) throw new Error('Retry requires an occurrence identity');
            var payload = {session_zid: sessionZid, row_ids: [parseInt(String(rowId), 10)]};
            var token = row && row.getAttribute('data-token-order');
            if (token) {
                if (!/^[0-9]+$/.test(token)) throw new Error('Invalid retry token order');
                payload.token_orders = [Number(token)];
            }
            return payload;
        }

        function readRetryResponse(response) {
            return readJsonResponse(response,'Retry failed').then(function(result) {
                var payload = result.data;
                if (!result.ok || (payload && payload.status === 'error')) throw new Error(formatErrorWithTrace(result,'Retry failed'));
                return result.data;
            });
        }

        /** @param {number|string} rowId @param {HTMLButtonElement} btnElement */
        function retryRow(rowId, btnElement) {
            if (!workspaceCommandsReady()) return;
            if (isServerDisabled()) {
                window.showToast('Retry unavailable: server interaction is disabled', 'warning');
                return;
            }
            var curZid = getSessionZid();
            if (!curZid) {
                var sessZidEl = document.getElementById('session-zid');
                curZid = sessZidEl ? (sessZidEl.textContent || sessZidEl.innerText || "").trim() : "";
            }
            if (!curZid) {
                if (typeof window.showToast === 'function') window.showToast("Session ZID missing.", "error");
                return;
            }

            var tr = (document.querySelector('tr[data-row-id="' + rowId + '"]'));
            var retryPayload;
            try { retryPayload = rowRetryPayload(curZid, rowId, tr); }
            catch (error) {
                window.showToast('Retry unavailable: ' + error.message, 'error');
                return;
            }
            var transCell = null;
            var cellDiv = null;
            if (tr) {
                var cell = tr.querySelector('td.col-translation, td[data-col="WordDestination"], td[data-col="word_translation"]');
                if (cell) {
                    transCell = cell;
                    cellDiv = (cell.querySelector('.scrollable-cell')) || cell;
                }
            }
            if (btnElement) {
                btnElement.disabled = true;
            }
            if (transCell) {
                transCell.removeAttribute('title');
                transCell.removeAttribute('data-provenance');
                transCell.removeAttribute('data-orig-title');
            }
            if (cellDiv && cellDiv !== transCell) {
                cellDiv.removeAttribute('title');
                cellDiv.removeAttribute('data-orig-title');
            }
            if (cellDiv) {
                var retryProv = (typeof getLemmaBaseProvider === 'function') ? getLemmaBaseProvider() : '';
                var retryLabel = (typeof formatProviderSkeletonLabel === 'function') ? formatProviderSkeletonLabel(retryProv) : 'Loading...';
                var skelSpan = document.createElement('span');
                skelSpan.className = 'skeleton-loader kw-skeleton-cell';
                skelSpan.setAttribute('data-pending', 'true');
                skelSpan.setAttribute('data-skeleton-placeholder', 'true');
                skelSpan.setAttribute('data-testid', 'kw-skeleton-cell');
                skelSpan.setAttribute('title', retryLabel);
                skelSpan.textContent = retryLabel;
                cellDiv.innerHTML = '';
                cellDiv.appendChild(skelSpan);
            }

            var token = getApiToken ? getApiToken() : "";
            var headers = {
                'Content-Type': 'application/json',
                'Accept': 'application/json'
            };
            if (token) headers['X-API-Token'] = token;

            return fetch(resolveBackendUrl('/session/retry'), {
                method: 'POST',
                headers: headers,
                body: JSON.stringify(retryPayload)
            })
            .then(function(res) {
                return readRetryResponse(res);
            })
            .then(function(resObj) {
                var data = (resObj && resObj.data) ? resObj.data : resObj;
                if (data && data.rows && window.receiveUpdate) {
                    window.receiveUpdate(data);
                } else if (data && data.status === 'success') {
                    return readSessionStatus(curZid, {method: 'GET'})
                        .then(function(r) { if (!r.ok) throw new Error(formatErrorWithTrace(r,'View unavailable')); return r.data; })
                        .then(function(d) {
                            var statusData = (d && d.data) ? d.data : d;
                            if (statusData && statusData.rows && window.receiveUpdate) {
                                window.receiveUpdate(statusData);
                            }
                        }).catch(function(err) { window.showToast('Retry view refresh failed: '+formatErrorWithTrace(err,'View unavailable'),'error'); });
                }
            })
            .catch(function(err) {
                if (cellDiv) {
                    cellDiv.innerHTML = '';
                    cellDiv.removeAttribute('title');
                    cellDiv.removeAttribute('data-orig-title');
                }
                if (transCell) {
                    transCell.removeAttribute('title');
                    transCell.removeAttribute('data-provenance');
                    transCell.removeAttribute('data-orig-title');
                    transCell.setAttribute('data-orig-html', '');
                }
                if (typeof window.showToast === 'function') {
                    window.showToast("Retry failed: " + formatErrorWithTrace(err,'Operation failed'), "error");
                }
            })
            .finally(function() {
                if (btnElement) {
                    btnElement.disabled = false;
                }
            });
        }
        window.retryRow = retryRow;

        var sessionRetries = new Map();

        /** @param {string=} sessionZid */
        function retrySession(sessionZid) {
            if (isServerDisabled()) {
                window.showToast('Retry unavailable: server interaction is disabled', 'warning');
                return;
            }
            var origin = operationOrigin();
            var curZid = sessionZid || origin.session;
            if (!curZid) return;
            var pending = sessionRetries.get(curZid);
            if (pending && currentOperation(pending.origin)) return pending.promise;
            var owner = {origin: origin, promise: null};
            function activeRetry() {
                return sessionRetries.get(curZid) === owner && currentOperation(origin);
            }
            sessionRetries.set(curZid, owner);
            var token = getApiToken ? getApiToken() : "";
            var headers = {
                'Content-Type': 'application/json',
                'Accept': 'application/json'
            };
            if (token) headers['X-API-Token'] = token;

            if (typeof window.showToast === 'function') {
                window.showToast("Retrying unresolved translations...", "info");
            }

            owner.promise = Promise.resolve().then(function() {
                return fetch(resolveBackendUrl('/session/retry'), {
                    method: 'POST',
                    headers: headers,
                    body: JSON.stringify({session_zid: curZid})
                });
            }).then(readRetryResponse)
            .then(function(resObj) {
                if (!activeRetry()) return;
                var data = (resObj && resObj.data) ? resObj.data : resObj;
                if (data && curZid === origin.session && window.receiveUpdate) {
                    window.receiveUpdate(data);
                }
                if (typeof window.showToast === 'function') {
                    window.showToast("Retry complete", "success");
                }
                return data;
            })
            .catch(function(err) {
                if (!activeRetry()) return;
                if (typeof window.showToast === 'function') {
                    window.showToast("Retry failed: " + safeOperationError(err), "error");
                }
                if (typeof window.cleanupOrphanSkeletons === 'function') {
                    window.cleanupOrphanSkeletons();
                }
            }).finally(function() {
                if (sessionRetries.get(curZid) === owner) sessionRetries.delete(curZid);
            });
            return owner.promise;
        }
        window.retrySession = retrySession;

        var saveState = {phase: 'idle', promise: null};
        var unresolvedDeletionSave = null;
        var streamRecovery = null;
         var selectionSaveTimer = null;
         var nativeSaveSnapshot = null;

        window.captureSaveSnapshot = function() {
            if (saveState.promise) throw new Error('A save is already pending');
            if (nativeSaveSnapshot) throw new Error('A native save is already pending');
            statusRead = null;
            nativeSaveSnapshot = {deltas: JSON.parse(window.getDeltas()), revision: membershipRevision, session: getSessionZid()};
            return JSON.stringify(nativeSaveSnapshot.deltas);
        };
        window.abortSaveSnapshot = function() { nativeSaveSnapshot = null; };
        window.acknowledgeSaveSnapshot = function(serialized, response) {
            var snapshot = matchingNativeSnapshot(serialized);
            var acknowledgment = response ? JSON.parse(response) : null;
            if (response && !successfulSaveResponse({ok: true}, acknowledgment)) throw new Error('Native save failed; changes retained');
            var needsRead = nativeSnapshotNeedsRead(snapshot, response);
            acknowledgeValues(snapshot.deltas, acknowledgment && (acknowledgment.data || acknowledgment));
            nativeSaveSnapshot = null;
            if (needsRead) reconcileNativeSelections(snapshot.session);
            notifyDirtyState();
            return window.isDirty();
        };

        function matchingNativeSnapshot(serialized) {
            var snapshot = nativeSaveSnapshot;
            if (!snapshot || JSON.stringify(snapshot.deltas) !== serialized) {
                throw new Error('Save acknowledgment does not match the submitted snapshot');
            }
            if (!isCurrentSaveSession(snapshot)) nativeSaveSnapshot = null;
            assertCurrentSave(snapshot);
            return snapshot;
        }

        function nativeSnapshotNeedsRead(snapshot, response) {
            return saveState.phase === 'reconcile_failed' || (response && membershipRevision !== snapshot.revision);
        }

        function reconcileNativeSelections(session) {
            saveState.phase = 'reconciling';
            try {
                var response = JSON.parse(window.ahkCall('get_shared_selection', JSON.stringify({session_zid: session, accept_updates: false})));
                assertCurrentSave({session: session});
                window.applySharedSelection(selectionReadResult(response));
                saveState.phase = 'idle';
            } catch (err) {
                saveState.phase = 'reconcile_failed';
                throw err;
            }
        }

        function assertCurrentSave(context) {
            if (!isCurrentSaveSession(context)) {
                throw new Error('Save response belongs to an inactive session or mount');
            }
        }

        function isCurrentSaveSession(context) {
            return window.__deskInstanceId === myDeskInstanceId && getSessionZid() === context.session;
        }

        function successfulSaveResponse(res, data) {
            return res.ok && (data.ok || data.status === 'success');
        }

        function selectionReadResult(response) {
            var data = response.data || response;
            if (response.ok === false || response.status === 'error' || !data.shared_selection) {
                throw new Error(formatErrorWithTrace(response, 'Selection reconciliation failed'));
            }
            return data.shared_selection;
        }

        function reconcileSelections(context) {
            assertCurrentSave(context);
            saveState.phase = 'reconciling';
            return readSharedSelections(context).then(function(membership) {
                assertCurrentSave(context);
                window.applySharedSelection(membership);
            }).catch(function(err) {
                if (isCurrentSaveSession(context)) saveState.phase = 'reconcile_failed';
                throw err;
            });
        }

        function readSharedSelections(context) {
            var body = JSON.stringify({session_zid: context.session, accept_updates: false});
            var request;
            if (window.ahkCall && (document.documentMode || typeof fetch === 'undefined')) {
                request = Promise.resolve().then(function() {
                    return JSON.parse(window.ahkCall('get_shared_selection', body));
                });
            } else if (isServerDisabled()) {
                return Promise.reject(new Error('Membership unavailable: server interaction is disabled'));
            } else {
                var endpoint = (context.serverUrl || SERVER_URL).replace(/\/+$/, '') + '/internal/selection';
                var headers = {'Content-Type': 'application/json'};
                var token = getApiToken();
                if (token) headers['X-API-Token'] = token;
                request = fetch(endpoint, {method: 'POST', headers: headers, body: body}).then(function(res) {
                    if (!res.ok) throw new Error('Selection reconciliation failed with status ' + res.status);
                    return res.json();
                });
            }
            return request.then(selectionReadResult);
        }

        function retryFailedSynchronization() {
            if (selectionBridge && selectionBridge.phase === 'recovering') {
                pollSelectionBridge(selectionBridge);
                return;
            }
            resumeMountedStream();
        }

        function recoveryRetryKey(event) {
            if (event.key === 'Enter' || event.key === ' ') {
                event.preventDefault();
                retryFailedSynchronization();
            }
        }

        function projectRecoveryRetry(indicator, status, header) {
            indicator.hidden = !header && status !== 'failed';
            if (status === 'failed') {
                if (!header) indicator.textContent = (indicator.parentNode && indicator.parentNode.classList && indicator.parentNode.classList.contains('kw-workspace-tab-bar')) ? '!' : 'Sync failed - retry';
                indicator.setAttribute('role', 'button');
                indicator.setAttribute('tabindex', '0');
                indicator.setAttribute('aria-label', 'Retry session synchronization');
                indicator.onclick = retryFailedSynchronization;
                indicator.onkeydown = recoveryRetryKey;
            } else {
                indicator.removeAttribute('role');
                indicator.removeAttribute('tabindex');
                indicator.removeAttribute('aria-label');
                indicator.onclick = null;
                indicator.onkeydown = null;
            }
        }

        function updateSyncFeedback(status, message) {
            var header = document.getElementById('session-header');
            var indicator = document.getElementById('sse-status-indicator');
            if (!indicator) {
                indicator = document.createElement('span');
                indicator.id = 'sse-status-indicator';
                indicator.className = 'kw-sse-status';
                indicator.setAttribute('data-testid', 'kw-sse-status');
                var tabs = document.querySelector('.kw-workspace-tab-bar .kw-tab-track');
                (header || (tabs && tabs.parentNode) || document.body).appendChild(indicator);
            } else if (!indicator.getAttribute('data-testid')) {
                indicator.setAttribute('data-testid', 'kw-sse-status');
            }
            if (status) {
                indicator.setAttribute('data-sync', status);
            } else {
                indicator.removeAttribute('data-sync');
            }
            if (message) {
                indicator.setAttribute('data-sync-message', message);
                indicator.title = message;
            } else {
                indicator.removeAttribute('data-sync-message');
            }
            projectRecoveryRetry(indicator, status, header);
        }

        function assertCurrentRecovery(recovery) {
            assertCurrentSave(recovery.context);
            if (recovery !== streamRecovery || recovery.phase === 'cancelled') {
                throw new Error('Membership recovery was cancelled');
            }
            var bridge = window.SSEBridge;
            if (!bridge || bridge.getActiveConnectionId() !== recovery.context.connectionId ||
                    bridge.getActiveZid() !== recovery.context.session) {
                throw new Error('Membership recovery belongs to an inactive connection');
            }
        }

        function invalidateStreamMembership() {
            if (!streamRecovery) return;
            streamRecovery.phase = 'cancelled';
            clearTimeout(streamRecovery.timer);
            streamRecovery.cancel(new Error('Membership recovery belongs to an inactive connection'));
        }
        window.invalidateStreamMembership = invalidateStreamMembership;

        window.noteStreamMutation = function() {
            statusRead = null;
        };

        function readCommittedStreamStatus(recovery) {
            if (!recovery.context.refreshStatus) return Promise.resolve();
            return readSessionStatus(recovery.context.session, {method: 'GET', committed: true}).then(function(response) {
                assertCurrentRecovery(recovery);
                var data = response.data && response.data.data ? response.data.data : response.data;
                if (!response.ok || !data || data.error_code || data.status === 'error' || !data.rows) {
                    throw new Error('Committed stream status is unavailable (' + response.status + ')');
                }
                window.receiveUpdate(data);
            });
        }

        function readStreamMembership(recovery, attempt) {
            assertCurrentRecovery(recovery);
            var revision = membershipRevision;
            return readCommittedStreamStatus(recovery).then(function() {
                assertCurrentRecovery(recovery);
                return readSharedSelections(recovery.context);
            }).then(function(membership) {
                assertCurrentRecovery(recovery);
                if (membershipRevision !== revision) throw new Error('Membership changed during synchronization');
                window.applySharedSelection(membership, { fromInitialSync: true });
            }).catch(function(err) {
                assertCurrentRecovery(recovery);
                if (attempt >= 3) throw err;
                return new Promise(function(resolve) {
                    recovery.timer = setTimeout(resolve, attempt * 500);
                }).then(function() { return readStreamMembership(recovery, attempt + 1); });
            });
        }

        function finishStreamRecovery(recovery, error) {
            assertCurrentRecovery(recovery);
            recovery.phase = error ? 'failed' : 'synced';
            if (error) {
                updateSyncFeedback('failed', error.message);
                window.showToast('Membership synchronization incomplete: ' + error.message, 'warning');
                throw error;
            }
            if (recovery.context && recovery.context.refreshStatus && window.SSEBridge && typeof window.SSEBridge.markCommittedRecoveryComplete === 'function') {
                window.SSEBridge.markCommittedRecoveryComplete(recovery.context.connectionId);
            }
            updateSyncFeedback('synced', 'Membership synchronized');
        }

        /** @param {{session?: string, connectionId?: number, serverUrl?: string}} [context] @returns {Promise<void>} */
        function reconcileStreamMembership(context) {
            context = context || {};
            context.session = context.session || getSessionZid();
            if (window.SSEBridge && window.SSEBridge.needsCommittedRecovery()) context.refreshStatus = true;
            if (isPendingStreamRecovery(context)) return streamRecovery.promise;
            invalidateStreamMembership();
            statusRead = null;
            var recovery = {context: context, phase: 'syncing', promise: null, cancel: null, timer: null};
            streamRecovery = recovery;
            var cancellation = new Promise(function(resolve, reject) { recovery.cancel = reject; });
            // Capture only the earlier core save, never a later save waiting on this recovery.
            var precedingSave = saveState.promise || Promise.resolve();
            var operation = precedingSave.then(function() {
                assertCurrentRecovery(recovery);
                updateSyncFeedback('syncing', 'Synchronizing membership...');
                return readStreamMembership(recovery, 1);
            }).then(function() { finishStreamRecovery(recovery, null); }, function(err) {
                finishStreamRecovery(recovery, err);
            });
            recovery.promise = Promise.race([operation, cancellation]);
            return recovery.promise;
        }
        window.reconcileStreamMembership = reconcileStreamMembership;

        function isPendingStreamRecovery(context) {
            return streamRecovery && streamRecovery.phase === 'syncing' &&
                streamRecovery.context.session === context.session &&
                streamRecovery.context.connectionId === context.connectionId;
        }

        function resumeMountedStream() {
            var bridge = window.SSEBridge;
            if (!bridge || bridge.getActiveZid() !== getSessionZid()) return;
            var indicator = document.getElementById('sse-status-indicator');
            if (!indicator || indicator.getAttribute('data-status') !== 'connected') return;
            reconcileStreamMembership({session: bridge.getActiveZid(), connectionId: bridge.getActiveConnectionId(),
                serverUrl: bridge.getServerUrl()}).catch(function(error) {
                // Non-fatal: stream membership recovery intentionally cancels when superseded by save/navigation.
                console.debug('[SSE] Mounted recovery stopped:', error.message);
            });
        }

        /** @param {Delta[]} snapshot */
        function acknowledgeSelections(snapshot) {
            var cards = window.WorkspaceTabs ? window.WorkspaceTabs.getCards() : [];
            snapshot.filter(function(d) { return d.column === 'DeskSelected'; }).forEach(function(d) {
                var isOverviewDelta = Boolean(d.overview) || Number(d.sentence_idx) === 0;
                var targetSent = (isOverviewDelta && d.target_sentence_idx !== undefined && d.target_sentence_idx !== null)
                    ? Number(d.target_sentence_idx)
                    : Number(d.sentence_idx);
                cards.forEach(function(card) {
                    var cardIsOverview = Number(card.sentence_idx) === 0;
                    if (isOverviewDelta !== cardIsOverview) return;
                    (card.words || []).forEach(function(word) {
                        var dLemma = d.target_lemma ? String(d.target_lemma).trim().toLowerCase() : '';
                        var wLemma = word.lemma ? String(word.lemma).trim().toLowerCase() : '';
                        if (dLemma && wLemma && wLemma !== dLemma) return;
                        var sentence = word.sentence_idx !== undefined ? word.sentence_idx : card.sentence_idx;
                        var targets = word.occurrence_targets || [{sentence_idx: sentence, token_order: word.token_order}];
                        var matches = targets.some(function(target) {
                            return Number(target.sentence_idx) === targetSent &&
                                Number(target.token_order) === Number(d.token_order);
                        });
                        if (matches) {
                            word.selected = d.value === '1' ? '1' : '0';
                        }
                    });
                });
                if (!cards.length) initialHighlights[String(d.row_id)] = d.value === '1';
            });
        }

        function rollbackRejectedEditDeltas(snapshot) {
            var reverted = false;
            for (var i = 0; i < snapshot.length; i++) {
                var d = snapshot[i];
                if (!d || d.column === 'DeskSelected' || d.column === '_delete') continue;
                var key = deltaIdentity(d);
                var baseline = acknowledgedValues[key];
                if (!baseline) continue;
                var restoreVal = baseline.value != null ? String(baseline.value) : '';
                projectCellValue(d, restoreVal);
                var cell = currentHistoryCell(d);
                if (cell) cell.classList.remove('dirty');
                baseline.current = restoreVal;
                delete acknowledgedValues[key];
                reverted = true;
            }
            if (reverted) {
                for (var h = historyStack.length - 1; h >= 0; h--) {
                    var act = historyStack[h];
                    if (act && act.type === 'edit') {
                        var match = snapshot.some(function(sd) {
                            if (!sd || sd.column !== act.column || Number(sd.row_id) !== Number(act.rowId)) return false;
                            if (sd.sentence_idx != null && act.sentenceIdx != null && Number(sd.sentence_idx) !== Number(act.sentenceIdx)) return false;
                            if (sd.token_order != null && act.tokenOrder != null && Number(sd.token_order) !== Number(act.tokenOrder)) return false;
                            return true;
                        });
                        if (match) {
                            historyStack.splice(h, 1);
                            if (historyIndex >= h) historyIndex--;
                        }
                    }
                }
                rebuildDeltas();
                updateToolbarState();
            }
        }

        /** @param {Delta[]} snapshot */
        function saveSnapshot(snapshot, context) {
            assertCurrentSave(context);
            var token = getApiToken();
            var headers = {'Content-Type': 'application/json'};
            if (token) headers['X-API-Token'] = token;
            var bodyObj = {session_zid: context.session, language: getSessionLang(), deltas: snapshot};
            var identified = (window.__CONFIG__ || {}).client_view_enabled &&
                !(window.ahkCall && (document.documentMode || typeof fetch === 'undefined')) &&
                snapshot.some(function(delta) { return delta.column === '_delete'; });
            if (identified) {
                var bytes = window.crypto.getRandomValues(new Uint8Array(16));
                bodyObj.save_request_id = Math.floor(Date.now() / 1000) + '-' +
                    Array.prototype.map.call(bytes, function(b) { return ('0' + b.toString(16)).slice(-2); }).join('');
                unresolvedDeletionSave = {body: bodyObj, origin: context};
            }
            var request;
            if (window.ahkCall && (document.documentMode || typeof fetch === 'undefined')) {
                var nativeBody = JSON.stringify(token ? Object.assign({}, bodyObj, {token: token}) : bodyObj);
                request = Promise.resolve().then(function() {
                    if (!window.ahkCall) throw new Error('Native bridge is no longer attached');
                    var data = JSON.parse(window.ahkCall('persist_selection', nativeBody));
                    return {ok: data.ok !== false && !data.error, status: data.ok !== false && !data.error ? 200 : 400, json: function() { return Promise.resolve(data); }};
                });
            } else {
                request = fetch(resolveBackendUrl('/session/save'), {
                    method: 'POST',
                    headers: headers,
                    body: JSON.stringify(bodyObj)
                });
            }
            return request.then(function(res) {
                return readJsonResponse(res, 'Save failed').then(function(parsed) {
                    assertCurrentSave(context);
                    var data = parsed.data || {};
                    var outcome = data.data || data;
                    if (identified && parsed.ok && outcome.status === 'uncommitted') {
                        unresolvedDeletionSave = null;
                        throw new Error('Delete Save was fenced. Review the pending changes and Save again.');
                    }
                    if (!successfulSaveResponse(parsed, data) ||
                        (identified && (outcome.session_zid !== context.session || !Array.isArray(outcome.deleted_rows)))) {
                        if (parsed.status === 400 || parsed.status === 422) {
                            if (identified && data.status === 'error' && data.error_code) unresolvedDeletionSave = null;
                            if (!context.retainRejectedEdits) rollbackRejectedEditDeltas(snapshot);
                        }
                        throw new Error(formatErrorWithTrace(data, 'Save failed'));
                    }
                    if (identified) unresolvedDeletionSave = null;
                    var needsRead = membershipRevision !== context.revision && snapshot.some(function(d) { return d.column === 'DeskSelected'; });
                    if (needsRead) saveState.phase = 'reconciling';
                    acknowledgeValues(snapshot, outcome);
                    if (needsRead) return reconcileSelections(context);
                });
            });
        }

        function resolveDeletionSave(context) {
            var pending = unresolvedDeletionSave;
            assertCurrentSave(pending.origin);
            var token = getApiToken();
            var headers = {'Content-Type': 'application/json'};
            if (token) headers['X-API-Token'] = token;
            return fetch(resolveBackendUrl('/session/save-receipt'), {
                method: 'POST',
                headers: headers,
                body: JSON.stringify(pending.body)
            }).then(function(response) {
                return readJsonResponse(response, 'Save recovery failed');
            }).then(function(parsed) {
                assertCurrentSave(context);
                var envelope = parsed.data || {};
                var data = envelope.data || envelope;
                if (parsed.ok && data.status === 'committed' && data.result && data.result.session_zid === context.session) {
                    acknowledgeValues(pending.body.deltas, data.result, pending.body.save_request_id);
                } else if (!parsed.ok || data.status !== 'uncommitted') {
                    throw new Error(formatErrorWithTrace(envelope, 'Save recovery failed'));
                }
                unresolvedDeletionSave = null;
                if (data.status === 'committed' && membershipRevision !== pending.origin.revision &&
                    pending.body.deltas.some(function(delta) { return delta.column === 'DeskSelected'; })) {
                    return reconcileSelections(context);
                }
            });
        }

        /** @param {boolean} selectionOnly @returns {Promise<void>} */
        function persistPending(selectionOnly, explicitRecovery, retainRejectedEdits) {
            if (nativeSaveSnapshot) return Promise.reject(new Error('A native save is already pending'));
            if (saveState.promise) {
                return saveState.promise.then(function() { return persistPending(selectionOnly, explicitRecovery, retainRejectedEdits); });
            }
            if (streamRecovery && streamRecovery.phase === 'cancelled') {
                return Promise.reject(new Error('Membership recovery belongs to an inactive connection'));
            }
            if (streamRecovery && streamRecovery.phase !== 'synced') {
                return streamRecovery.promise.then(function() { return persistPending(selectionOnly, explicitRecovery, retainRejectedEdits); });
            }
            var recoverDeletion = !!unresolvedDeletionSave;
            if (recoverDeletion && !explicitRecovery) {
                return Promise.reject(new Error('Delete Save outcome is unresolved. Use Save to recover it.'));
            }
            var snapshot = JSON.parse(window.getDeltas());
            if (selectionOnly) snapshot = snapshot.filter(function(d) { return d.column === 'DeskSelected'; });
            var retryRead = saveState.phase === 'reconcile_failed';
            if (!snapshot.length && !retryRead && !recoverDeletion) return Promise.resolve();
            if (!getSessionZid()) return Promise.reject(new Error('Session ZID missing'));
            if (!getSessionLang()) return Promise.reject(new Error('Session language missing'));
            // A command after this save needs a status read started after the write.
            statusRead = null;
            var button = (document.getElementById('kw-btn-save'));
            setButtonLoading(button, true, 'Saving...', 'Save (Ctrl+S)');
            var context = {session: getSessionZid(), revision: membershipRevision, retainRejectedEdits: retainRejectedEdits};
            saveState = {phase: 'saving', snapshot: snapshot, promise: Promise.resolve().then(function() {
                if (recoverDeletion) return resolveDeletionSave(context);
                return retryRead ? reconcileSelections(context) : saveSnapshot(snapshot, context);
            }).finally(function() {
                saveState = {phase: saveState.phase === 'reconcile_failed' ? 'reconcile_failed' : 'idle', promise: null};
                if (window.__deskInstanceId !== myDeskInstanceId || getSessionZid() !== context.session) return;
                setButtonLoading(button, false, '', 'Save (Ctrl+S)');
                updateToolbarState();
            })};
            return saveState.promise.then(function() {
                // Acknowledgment may expose a newer reversal of a submitted value.
                if (selectionOnly || retryRead || recoverDeletion) return persistPending(selectionOnly, explicitRecovery, retainRejectedEdits);
            });
        }

        function scheduleSelectionSave() {
            var hasNative = !!(window.ahkCall && (document.documentMode || typeof fetch === 'undefined'));
            if (isServerDisabled() && !hasNative) return;
            if (selectionSaveTimer) clearTimeout(selectionSaveTimer);
            selectionSaveTimer = setTimeout(function() {
                selectionSaveTimer = null;
                persistPending(true).catch(function(err) {
                    window.showToast('Selection save failed: ' + formatErrorWithTrace(err, 'Network error'), 'error');
                });
            }, 300);
        }

        window.flushPendingSaves = function() {
            var hasNative = !!(window.ahkCall && (document.documentMode || typeof fetch === 'undefined'));
            if (isServerDisabled() && !hasNative) {
                return Promise.resolve();
            }
            if (!getSessionLang()) return Promise.reject(new Error('Session language missing'));
            if (window.commitActiveEdit) window.commitActiveEdit();
            if (settleActiveTokenDrag(true)) {
                updateRowStyles();
                updateBidirectionalHighlights();
            }
            return preferenceCommands.flush().then(function() { return stateClient.flush(); }).then(function() {
                return persistPending(false, false, true);
            }).then(function() {
                if (window.isDirty()) return window.flushPendingSaves();
            });
        };
        function flushSavePhases(origin, recoveringDeletion, explicitRecovery) {
            if (recoveringDeletion) {
                return preferenceCommands.flush().then(function() {
                    assertCurrentSave(origin);
                    return persistPending(false, explicitRecovery);
                }).then(function() {
                    assertCurrentSave(origin);
                    return stateClient.flush();
                });
            }
            return preferenceCommands.flush().then(function() { return stateClient.flush(); }).then(function() {
                assertCurrentSave(origin);
                return persistPending(false, explicitRecovery);
            });
        }

        window.onSaveClick = function(quiet) {
            if (!workspaceCommandsReady()) return Promise.resolve(false);
            var hasNative = !!(window.ahkCall && (document.documentMode || typeof fetch === 'undefined'));
            if (isServerDisabled() && !hasNative) {
                window.showToast('Action unavailable: server interaction is disabled', 'warning');
                return Promise.resolve(false);
            }
            if (window.commitActiveEdit) window.commitActiveEdit();
            if (settleActiveTokenDrag(true)) {
                updateRowStyles();
                updateBidirectionalHighlights();
            }
            var origin = {session: getSessionZid()};
            var recoveringDeletion = !!unresolvedDeletionSave;
            return flushSavePhases(origin, recoveringDeletion, !quiet).then(function() {
                if (!isCurrentSaveSession(origin)) return false;
                if (!quiet) window.showToast('Edits saved successfully', 'success');
                return true;
            }).catch(function(err) {
                if (isCurrentSaveSession(origin) || (!recoveringDeletion && !unresolvedDeletionSave)) {
                    window.showToast('Save failed: ' + formatErrorWithTrace(err, 'Network error'), 'error');
                }
                return false;
            });
        };

         var autoSaveDebounceTimer = null;
        window.triggerAutoSaveOnEdit = function() {
            var uiCfg = window.__CONFIG__ || {};
            if (!uiCfg.auto_save_on_edit) return;
            if (autoSaveDebounceTimer) {
                clearTimeout(autoSaveDebounceTimer);
            }
            autoSaveDebounceTimer = setTimeout(function() {
                if (window.isDirty && window.isDirty() && typeof window.onSaveClick === 'function') {
                    window.onSaveClick(true);
                }
            }, 300);
        };

        var closeSaveAttempted = false;
        function performSilentAutoSaveOnClose() {
            if (closeSaveAttempted || unresolvedDeletionSave) return;
            if (isServerDisabled()) return;
            var uiCfg = window.__CONFIG__ || {};
            if (!uiCfg.auto_save_on_close) return;
            if (typeof window.commitActiveEdit === 'function') {
                try { window.commitActiveEdit(); } catch(e) { console.error('[AutoSave] commitActiveEdit failed:', e); }
            }
            if (!window.isDirty || !window.isDirty()) return;
            if (typeof fetch === 'undefined') return;
            var sZid = (typeof getSessionZid === 'function') ? getSessionZid() : null;
            if (!sZid) return;
            var deltasJson = [];
            try {
                deltasJson = JSON.parse(window.getDeltas());
            } catch(e) {
                console.error('[AutoSave] Failed to parse deltas JSON:', e);
                return;
            }
            if (!deltasJson || deltasJson.length === 0) return;

            var tok = (typeof getApiToken === 'function') ? getApiToken() : '';
            var headers = { 'Content-Type': 'application/json' };
            if (tok) headers['X-API-Token'] = tok;
            var bodyPayload = {
                session_zid: sZid,
                deltas: deltasJson,
                language: (typeof getSessionLang === 'function') ? getSessionLang() : ''
            };
            var bodyStr = JSON.stringify(bodyPayload);
            closeSaveAttempted = true;

            try {
                fetch(resolveBackendUrl('/session/save'), {
                    method: 'POST',
                    headers: headers,
                    body: bodyStr,
                    keepalive: true
                // Non-fatal: keepalive fetch routinely aborts during page unload/tab close.
                }).catch(function(err) { console.debug('[AutoSave] Keepalive save request rejected on close:', err); });
            } catch(e) {
                if (navigator && navigator.sendBeacon) {
                    try {
                        var beaconPayload = tok ? Object.assign({}, bodyPayload, { token: tok }) : bodyPayload;
                        var blob = new Blob([JSON.stringify(beaconPayload)], { type: 'application/json' });
                        navigator.sendBeacon(resolveBackendUrl('/session/save'), blob);
                    } catch(e2) {
                        // Non-fatal: sendBeacon fallback may be blocked or unavailable during page teardown.
                        console.debug("[AutoSave] sendBeacon fallback unavailable on close:", e2);
                    }
                }
            }
        }

        if (typeof window !== 'undefined' && window.addEventListener) {
            window.addEventListener('pagehide', performSilentAutoSaveOnClose);
            window.addEventListener('visibilitychange', function() {
                if (document.visibilityState === 'hidden') performSilentAutoSaveOnClose();
                else closeSaveAttempted = false;
            });
        }

        function operationOrigin() {
            return {session: getSessionZid(), mount: myDeskInstanceId, language: getSessionLang(),
                scope: window.WorkspaceTabs ? window.WorkspaceTabs.getActiveSentenceIdx() : 0};
        }
        function currentOperation(origin) {
            return window.__deskInstanceId === origin.mount && getSessionZid() === origin.session;
        }
        function safeOperationError(error) {
            return window.RewordOperation.error(error, [getApiToken()]);
        }
        function projectUpdate(state) {
            recordActionFeedback('Update',state);
            var button = document.getElementById('kw-btn-update');
            var busy = window.UpdateOperation.busy(state) || state.phase === 'unknown';
            if (button) {
                button.disabled = busy || isServerDisabled();
                button.textContent = busy ? 'Updating...' : 'Update';
            }
            var region = document.getElementById('kw-update-status');
            if (region) region.hidden = state.phase === 'succeeded';
            var message = document.getElementById('kw-update-message');
            if (message) message.textContent = state.message;
        }
        function readUpdate(origin) {
            lastManualStatusAt = Date.now();
            return readSessionStatus(origin.session, {method: 'GET'}).finally(function() {
                lastManualStatusAt = Date.now();
            });
        }
        function sendRecoveryReword(origin, targets) {
            if (!currentOperation(origin)) return Promise.reject(new Error("Inactive recovery origin"));
            var payload = {session_zid: origin.session, language: origin.language,
                target_coordinates: targets.map(function(target) {
                    var coord = {sentence_idx: Number(target.sentence_idx), token_order: Number(target.token_order)};
                    var targetLemma = (target && target.target_lemma !== undefined && target.target_lemma !== null)
                        ? String(target.target_lemma).trim()
                        : ((target && target.lemma !== undefined && target.lemma !== null) ? String(target.lemma).trim() : '');
                    if (targetLemma) coord.target_lemma = targetLemma;
                    return coord;
                }), row_ids: [], token_orders: []};
            var captured = {session: origin.session, scope: 0, count: targets.length,
                targets: payload, manifest: captureRewordManifest()};
            return rewordOperation.observe(captured, function() {
                statusRead = null;
                return fetch(resolveBackendUrl('/session/reword'), {
                    method: 'POST', headers: {'Content-Type': 'application/json', 'X-API-Token': getApiToken()},
                    body: JSON.stringify(payload)
                }).then(function(res) { return readJsonResponse(res, 'Re-word recovery failed'); })
                  .then(function(res) { return window.RewordOperation.response(res, origin.session, captured.manifest); });
            }).then(function(state) {
                if (state.phase === 'succeeded' || state.phase === 'skipped') return;
                throw {message: state.message, unknown: state.phase === 'uncertain'};
            });
        }
        var updateOperation = window.UpdateOperation.create({
            origin: operationOrigin, current: currentOperation,
            save: function() { return window.flushPendingSaves(); },
            read: readUpdate, apply: function(payload) { window.receiveUpdate(payload); },
            text: function(origin) {
                if (!currentOperation(origin)) throw new Error('Inactive recovery origin');
                return window.onRetextClick();
            },
            words: sendRecoveryReword, project: projectUpdate, error: safeOperationError,
            notify: function(message, kind) { window.showToast(message, kind); }
        });
        function saveSafeReload() {
            var origin = operationOrigin();
            return window.flushPendingSaves().then(function() {
                if (!currentOperation(origin)) return;
                if (window.onSessionReload) window.onSessionReload();
                else window.location.reload();
            }).catch(function(error) {
                window.showToast('Reload stopped: ' + safeOperationError(error), 'error');
            });
        }
        window.refreshUpdateView = updateOperation.refresh;
        var updateRefresh = document.getElementById('kw-update-refresh');
        if (updateRefresh) updateRefresh.onclick = updateOperation.refresh;
        var updateReload = document.getElementById('kw-update-reload');
        if (updateReload) updateReload.onclick = saveSafeReload;
        var updateDismiss = document.getElementById('kw-update-dismiss');
        if (updateDismiss) updateDismiss.onclick = function() {
            dismissActionFeedback('Update','kw-update-status');
        };
        window.onUpdateClick = function(forceReload) {
            if (isServerDisabled()) {
                window.showToast('Action unavailable: server interaction is disabled', 'warning');
                return Promise.resolve();
            }
            if (!workspaceCommandsReady()) return Promise.resolve();
            if (forceReload === true) return saveSafeReload();
            return updateOperation.submit();
        };

        function captureRetext() {
            var origin = operationOrigin();
            var cards = window.WorkspaceTabs ? window.WorkspaceTabs.getCards() : [];
            var indices = cards.map(function(card) { return Number(card.sentence_idx); });
            Object.keys(window.AppState.rows || {}).forEach(function(key) {
                indices.push(Number(window.AppState.rows[key].sentence_idx));
            });
            document.querySelectorAll('#lemma-table tr[data-sentence-idx]').forEach(function(row) {
                indices.push(Number(row.getAttribute('data-sentence-idx')));
            });
            origin.manifest = window.RetextOperation.sentenceManifest(indices);
            if (!origin.session || !origin.language || !origin.manifest.length) throw new Error('Re-text sentence identity is unavailable');
            return origin;
        }
        function projectRetext(state) {
            recordActionFeedback('Re-text',state);
            var button = document.getElementById('kw-btn-retext');
            if (button) {
                button.disabled = window.RetextOperation.busy(state) || isServerDisabled();
                button.textContent = window.RetextOperation.busy(state) ? 'Retexting...' : 'Re-text';
            }
            var status = document.getElementById('kw-retext-status');
            if (status) status.hidden = ['failed','unknown','saved_view_failed','skipped'].indexOf(state.phase) === -1;
            var message = document.getElementById('kw-retext-message');
            if (message) message.textContent = state.message;
        }
        function sendRetext(origin) {
            statusRead = null;
            var payload = {session_zid:origin.session, language:origin.language,
                retext_request_id:origin.id};
            return fetch(resolveBackendUrl('/session/retext'), {method:'POST',
                headers:{'Content-Type':'application/json','X-API-Token':getApiToken()},body:JSON.stringify(payload)})
                .then(function(response) { return readJsonResponse(response,'Re-text failed'); });
        }
        function patchRetextCard(card, result) {
            var index = Number(card.sentence_idx);
            var value = index === 0 ? result.text : result.sentences[index];
            if (value === undefined) return;
            card.translated_text = value;
            card.text_result_state = 'committed';
            var provenance = (result.provenances || {})[index] || result.payload.text_provenance || result.payload.textProvenance;
            if (provenance) card.text_provenance = provenance;
        }
        function applyRetext(result, origin) {
            if (!currentOperation(origin)) return;
            var cards = window.WorkspaceTabs ? window.WorkspaceTabs.getCards() : [];
            cards.forEach(function(card) { patchRetextCard(card,result); });
            window.AppState.translatedText = result.text;
            window.AppState.translated_text = result.text;
            window.AppState.sentence_translation = result.text;
            window.AppState.textTranslationStatus = 'success';
            window.AppState.textTranslationFailed = false;
            window.receiveUpdate({stage:'translated_text',status:'success',translatedText:result.text,
                sentences:result.sentences,text_provenance:result.payload.text_provenance,
                textProvenance:result.payload.textProvenance,active_text_provider:result.payload.active_text_provider});
            if (window.projectPendingEdits) window.projectPendingEdits();
        }
        function retextRecovery(response, origin) {
            var payload = window.UpdateOperation.view(response,origin.session);
            if (!Array.isArray(payload.sentences)) throw new Error('Committed sentence records are unavailable');
            var mapping = Object.create(null);
            var provenances = Object.create(null);
            payload.sentences.forEach(function(record) {
                mapping[record.sentence_index] = record.sentence_destination;
                provenances[record.sentence_index] = record.text_provenance;
            });
            return {payload:payload, sentences:window.RetextOperation.mapping(mapping,origin.manifest),
                provenances:provenances,text:window.RetextOperation.text(payload)};
        }
        var retextOperation = window.RetextOperation.create({
            client:'retext-' + Date.now() + '-' + Math.random().toString(36).slice(2),
            capture:captureRetext,current:currentOperation,project:projectRetext,
            save:function() { return window.flushPendingSaves(); },send:sendRetext,apply:applyRetext,
            read:function(origin) { return readSessionStatus(origin.session,{method:'GET',committed:true}); },
            recovery:retextRecovery,error:safeOperationError,
            notify:function(message,kind) { window.showToast(message,kind); },
            // Non-fatal observer: RetextOperation already projects visible failure banner/toast before invoking observe.
            observe:function(error) { console.debug('Re-text outcome retained:',safeOperationError(error)); },
            dismiss:function() { dismissActionFeedback('Re-text','kw-retext-status'); }
        });
        var retextRefresh = document.getElementById('kw-retext-refresh');
        if (retextRefresh) retextRefresh.onclick = retextOperation.refresh;
        var retextDismiss = document.getElementById('kw-retext-dismiss');
        if (retextDismiss) retextDismiss.onclick = retextOperation.dismiss;
        window.onRetextClick = function() {
            if (typeof fetch === 'undefined') {
                window.showToast('Retext unavailable in this environment.','warning');
                return Promise.resolve();
            }
            if (isServerDisabled()) {
                window.showToast('Action unavailable: server interaction is disabled', 'warning');
                return Promise.resolve();
            }
            if (!workspaceCommandsReady()) return Promise.resolve();
            try { return retextOperation.submit(); }
            catch (error) {
                window.showToast('Re-text stopped: ' + safeOperationError(error),'error');
                return Promise.resolve();
            }
        };

        function captureRewordManifest() {
            var manifest = Object.create(null);
            var rows = (window.AppState && window.AppState.rows) || {};
            Object.keys(rows).forEach(function(key) {
                manifest[key] = {token_order: rows[key].token_order, sentence_idx: rows[key].sentence_idx};
            });
            document.querySelectorAll('#lemma-table tr[data-row-id]').forEach(function(row) {
                if (Number(row.dataset.sentenceIdx) > 0) {
                    manifest[row.dataset.rowId] = {token_order: row.dataset.tokenOrder, sentence_idx: row.dataset.sentenceIdx};
                }
            });
            return manifest;
        }
        window.onRewordClick = function() {
            if (isServerDisabled()) {
                window.showToast("Action unavailable: server interaction is disabled", "warning");
                return;
            }
            if (window.commitActiveEdit) window.commitActiveEdit();
            // A status response begun before this mutation cannot describe its result.
            statusRead = null;
            var rows = [];
            var tokenOrders = [];
            var targetCoordinates = [];

            var tableSelectedRows = [];
            if (typeof tableRows !== 'undefined' && tableRows) {
                for (var i = 0; i < tableRows.length; i++) {
                    var tr = tableRows[i];
                    var trId = String(tr.getAttribute('data-row-id'));
                    var isTrSel = tr.classList.contains('selected') || tr.classList.contains('kw-row-selected') || tr.getAttribute('data-selected') === '1' || (typeof selectedRowIdsMap !== 'undefined' && selectedRowIdsMap.hasOwnProperty(trId));
                    if (isTrSel && tr.getAttribute('data-deleted') !== 'true') {
                        var grp = getRowGroupIds(tr);
                        for (var p = 0; p < grp.length; p++) {
                            var pInt = parseInt(String(grp[p]), 10);
                            if (!isNaN(pInt) && tableSelectedRows.indexOf(pInt) === -1) tableSelectedRows.push(pInt);
                        }
                    }
                }
            }
            if (tableSelectedRows.length === 0) {
                var selArr = (typeof getSelectedRowsArray === 'function') ? getSelectedRowsArray() : [];
                for (var s = 0; s < selArr.length; s++) {
                    var sInt = parseInt(String(selArr[s]), 10);
                    if (!isNaN(sInt) && tableSelectedRows.indexOf(sInt) === -1) tableSelectedRows.push(sInt);
                }
            }

            var visibleActiveTokens = getVisibleActiveTokenSelections();
            var hasActiveTokens = visibleActiveTokens.length > 0;
            var activeTokenRows = [];
            var activeHasMatchingSelection = false;
            if (hasActiveTokens) {
                for (var a = 0; a < visibleActiveTokens.length; a++) {
                    var item = visibleActiveTokens[a];
                    var itemRowIds = (item.atomic_row_ids && item.atomic_row_ids.length > 0)
                        ? item.atomic_row_ids
                        : ((item.row_ids && item.row_ids.length > 0)
                            ? item.row_ids
                            : ((item.atomic_id !== undefined && item.atomic_id !== null) ? [item.atomic_id] : []));
                    if (itemRowIds.length === 0 && item.visual_idx !== undefined && item.visual_idx !== null) {
                        var td = findTokenDataByVisualIdx(Number(item.visual_idx));
                        itemRowIds = td ? (td.atomic_row_ids || td.row_ids || []) : [];
                    }
                    for (var rIdx = 0; rIdx < itemRowIds.length; rIdx++) {
                        var rInt = parseInt(String(itemRowIds[rIdx]), 10);
                        if (!isNaN(rInt)) {
                            if (activeTokenRows.indexOf(rInt) === -1) activeTokenRows.push(rInt);
                            if (typeof selectedRowIdsMap !== 'undefined' && selectedRowIdsMap.hasOwnProperty(String(rInt))) {
                                activeHasMatchingSelection = true;
                            }
                        }
                    }
                }
            }

            if (hasActiveTokens && activeTokenRows.length > 0 && activeHasMatchingSelection) {
                // 1. Token-scoped (targeted) selection
                for (var a = 0; a < visibleActiveTokens.length; a++) {
                    var item = visibleActiveTokens[a];
                    if (item.visual_idx !== undefined && item.visual_idx !== null) {
                        targetCoordinates.push({
                            visual_idx: item.visual_idx,
                            sentence_idx: item.sentence_idx,
                            token_order: item.token_order,
                            atomic_id: item.atomic_id,
                            lemma: item.lemma
                        });
                    }
                    if (item.token_order !== undefined && item.token_order !== null && String(item.token_order).trim() !== '') {
                        if (tokenOrders.indexOf(item.token_order) === -1) {
                            tokenOrders.push(item.token_order);
                        }
                    }
                }
                rows = activeTokenRows;
            } else {
                // 2. Row-scoped selection (from #lemma-table directly): unroll data-all-row-ids
                if (typeof tableRows !== 'undefined' && tableRows) {
                    for (var i = 0; i < tableRows.length; i++) {
                        var tr = tableRows[i];
                        var trId = String(tr.getAttribute('data-row-id'));
                        var isTrSel = tr.classList.contains('selected') || tr.classList.contains('kw-row-selected') || tr.getAttribute('data-selected') === '1' || (typeof selectedRowIdsMap !== 'undefined' && selectedRowIdsMap.hasOwnProperty(trId));
                        if (isTrSel && tr.getAttribute('data-deleted') !== 'true') {
                            if (isLookupMode()) {
                                var rowTargets = getLookupRowTargets(tr);
                                if (!rowTargets.length) {
                                    window.showToast('Re-word unavailable: missing occurrence identity', 'error');
                                    return;
                                }
                                rowTargets.forEach(function(target) {
                                    var exists = targetCoordinates.some(function(current) {
                                        return current.sentence_idx === target.sentence_idx && current.token_order === target.token_order;
                                    });
                                    if (!exists) targetCoordinates.push(target);
                                });
                            }
                            var grp = getRowGroupIds(tr);
                            for (var p = 0; p < grp.length; p++) {
                                var pInt = parseInt(String(grp[p]), 10);
                                if (!isNaN(pInt) && rows.indexOf(pInt) === -1) rows.push(pInt);
                            }
                        }
                    }
                }
                if (rows.length === 0) {
                    rows = getSelectedRowsArray();
                }
                tokenOrders = (typeof getSelectedTokenOrdersArray === 'function') ? getSelectedTokenOrdersArray() : [];
            }
            if (!rows.length && !tokenOrders.length) {
                window.showToast("Please select rows to re-word.", "warning");
                return;
            }
            if (typeof fetch === 'undefined') {
                window.showToast("Reword unavailable in this environment.", "warning");
                return;
            }
            var sZid = getSessionZid();
            if (!sZid) {
                window.showToast("Session ZID missing.", "error");
                return;
            }
            var sLang = getSessionLang();
            if (!sLang) {
                window.showToast("Session language missing.", "error");
                return;
            }
            var tok = getApiToken();
            var headers = { 'Content-Type': 'application/json' };
            if (tok) headers['X-API-Token'] = tok;
            var actCard = (window.WorkspaceTabs && typeof window.WorkspaceTabs.getActiveCard === 'function')
                ? window.WorkspaceTabs.getActiveCard()
                : null;
            var curSentIdx = (actCard && actCard.sentence_idx !== undefined && actCard.sentence_idx !== null)
                ? actCard.sentence_idx
                : 0;
            var bodyPayload = {
                session_zid: sZid,
                row_ids: rows,
                token_orders: tokenOrders,
                language: getSessionLang(),
                sentence_idx: curSentIdx
            };
            if (targetCoordinates.length > 0) {
                bodyPayload.target_coordinates = targetCoordinates;
                var visualTargets = targetCoordinates.filter(function(c) { return c.visual_idx !== undefined && c.visual_idx !== null; });
                if (visualTargets.length) bodyPayload.visual_indices = visualTargets.map(function(c) { return c.visual_idx; });
            }

            var origin = {session: sZid, count: rows.length, scope: curSentIdx, targets: bodyPayload,
                manifest: captureRewordManifest()};
            return rewordOperation.submit(origin, function() {
                return fetch(resolveBackendUrl('/session/reword'), {
                    method: 'POST', headers: headers, body: JSON.stringify(bodyPayload)
                }).then(function(res) { return readJsonResponse(res, 'Re-word failed'); }).then(function(response) {
                    return window.RewordOperation.response(response, sZid, origin.manifest);
                });
            });
        };

        function projectExportButton(state) {
            var button = document.getElementById('kw-btn-export') || document.getElementById('kw-export-btn');
            if (!button) return;
            if (!button.hasAttribute('data-default-text')) button.setAttribute('data-default-text',button.textContent);
            var busy = window.ExportOperation.busy(state);
            button.disabled = busy;
            button.textContent = busy ? 'Exporting...' : button.getAttribute('data-default-text');
        }
        function projectExportBanner(state) {
            var status = document.getElementById('kw-export-status');
            if (status) status.hidden = ['failed','unknown','partial','skipped'].indexOf(state.phase) === -1;
            var msgEl = document.getElementById('kw-export-message');
            if (msgEl) msgEl.textContent = state.message;
            var resendEl = document.getElementById('kw-export-resend');
            if (resendEl) resendEl.hidden = !window.ExportOperation.risky(state);
        }
        function projectExport(item) {
            recordActionFeedback('Export',item.state);
            projectExportButton(item.state);
            projectExportBanner(item.state);
            if (item.command.lookup) setStatusMessage(item.state.message,item.state.phase !== 'succeeded');
        }
        function sendExport(item) {
            if (item.command.lookup) item.command.payload.fingerprint = FINGERPRINT;
            return fetch(resolveBackendUrl(item.command.path),{method:'POST',
                headers:{'Content-Type':'application/json','X-API-Token':getApiToken()},
                body:JSON.stringify(item.command.payload)}).then(function(res) {
                    return readJsonResponse(res, 'Export failed');
                });
        }
        var exportOperation = window.ExportOperation.create({
            current:currentOperation,project:projectExport,save:function() { return window.flushPendingSaves(); },
            send:sendExport,prepare:prepareExport,error:safeOperationError,
            notify:function(message,kind) { window.showToast(message,kind); },
            // Non-fatal observer: ExportOperation already projects visible failure banner/toast before invoking observe.
            observe:function(error) { console.debug('Export outcome retained:',safeOperationError(error)); },
            dismiss:function() { dismissActionFeedback('Export','kw-export-status'); }
        });
        var exportResendBtn = document.getElementById('kw-export-resend');
        if (exportResendBtn) exportResendBtn.onclick = exportOperation.resend;
        var exportDismissBtn = document.getElementById('kw-export-dismiss');
        if (exportDismissBtn) exportDismissBtn.onclick = exportOperation.dismiss;
        function startExport(path,lookup) {
            return exportOperation.submit({origin:operationOrigin(),path:path,payload:null,lookup:lookup});
        }
        function prepareExport(item) {
            var origin = item.origin;
            if (!origin.session || !origin.language) throw new Error('Export session identity is unavailable');
            if (operationOrigin().scope !== origin.scope) throw new Error('Card changed before export dispatch; review selection and export again.');
            var payload = item.command.lookup ? captureLookupExport() : captureMainExport();
            payload.session_zid = origin.session;
            payload.language = origin.language;
            return payload;
        }
        function captureLookupExport() {
            var payload = {selected_row_ids:getSelectedRowIds(),fingerprint:FINGERPRINT};
            var targets = collectCheckedExportTargets();
            if (targets.length) payload.target_coordinates = targets;
            return payload;
        }
        window.submitLookupExport = function() {
            if (!workspaceCommandsReady()) return;
            if (exportOperation.blocked()) { exportOperation.repeat(); return; }
            if (window.commitActiveEdit) window.commitActiveEdit();
            startExport('/api/v1/export',true);
        };
        function activeExportCardRowIds(activeCard) {
            if (!activeCard || !(activeCard.sentence_idx > 0) || !activeCard.words) return null;
            var cardRowIds = {};
            activeCard.words.forEach(function(wObj) {
                cardRowIds[String(wObj.row_id)] = true;
                (wObj.all_row_ids || []).forEach(function(id) { cardRowIds[String(id)] = true; });
            });
            return cardRowIds;
        }
        function trMatchesCard(tr, cardRowIds) {
            if (!cardRowIds) return true;
            return getRowGroupIds(tr).some(function(id) { return cardRowIds.hasOwnProperty(String(id)); });
        }
        function appendTrTargets(tr, targets, seen) {
            rowOccurrenceTargets(tr, null).forEach(function(t) {
                addExportTarget(targets, seen, t.sentence_idx, t.token_order);
            });
        }
        function tokenItemRowIds(item) {
            if (item.atomic_row_ids && item.atomic_row_ids.length) return item.atomic_row_ids;
            return item.row_ids || [];
        }
        function appendTokenRowTargets(item, trList, targets, seen) {
            var rowIdSet = {};
            tokenItemRowIds(item).forEach(function(id) { rowIdSet[String(id)] = true; });
            Array.prototype.forEach.call(trList || [], function(tr) {
                if (getRowGroupIds(tr).some(function(id) { return rowIdSet[String(id)]; })) appendTrTargets(tr, targets, seen);
            });
        }
        function appendTokenItemTargets(item, activeSent, trList, targets, seen) {
            if (activeSent > 0 && Number(item.sentence_idx) > 0 && Number(item.sentence_idx) !== activeSent) return;
            if (Number(item.sentence_idx) > 0 && /^[0-9]+$/.test(String(item.token_order))) {
                addExportTarget(targets, seen, item.sentence_idx, item.token_order);
                return;
            }
            appendTokenRowTargets(item, trList, targets, seen);
        }
        function collectTokenExportTargets(activeCard, trList) {
            var targets = [], seen = {};
            var activeSent = (activeCard && activeCard.sentence_idx > 0) ? Number(activeCard.sentence_idx) : 0;
            getVisibleActiveTokenSelections().forEach(function(item) {
                appendTokenItemTargets(item, activeSent, trList, targets, seen);
            });
            return targets;
        }
        function isExportRowSelected(tr) {
            if (!tr || tr.getAttribute('data-deleted') === 'true') return false;
            var trId = String(tr.getAttribute('data-row-id'));
            if (tr.classList.contains('selected') || tr.classList.contains('kw-row-selected')) return true;
            if (tr.getAttribute('data-selected') === '1') return true;
            return typeof selectedRowIdsMap !== 'undefined' && selectedRowIdsMap.hasOwnProperty(trId);
        }
        function collectFallbackRowTargets(selectedRows, cardRowIds, targets, seen) {
            (selectedRows || []).forEach(function(rId) {
                var tr = document.querySelector('#lemma-table tbody tr[data-row-id="' + rId + '"]');
                if (tr && tr.getAttribute('data-deleted') !== 'true' && trMatchesCard(tr, cardRowIds)) appendTrTargets(tr, targets, seen);
            });
        }
        function collectRowExportTargets(activeCard, trList, selectedRows) {
            var targets = [], seen = {}, cardRowIds = activeExportCardRowIds(activeCard);
            Array.prototype.forEach.call(trList || [], function(tr) {
                if (isExportRowSelected(tr) && trMatchesCard(tr, cardRowIds)) appendTrTargets(tr, targets, seen);
            });
            if (!targets.length) collectFallbackRowTargets(selectedRows, cardRowIds, targets, seen);
            return targets;
        }
        function appendExportRowId(rows,value) {
            var number = parseInt(String(value),10);
            if (!isNaN(number) && rows.indexOf(number) === -1) rows.push(number);
        }
        function selectedExportRows(trList) {
            var rows = [];
            Array.prototype.forEach.call(trList,function(tr) {
                if (isExportRowSelected(tr)) getRowGroupIds(tr).forEach(function(id) { appendExportRowId(rows,id); });
            });
            if (!rows.length) getSelectedRowsArray().forEach(function(id) { appendExportRowId(rows,id); });
            return rows;
        }
        function exportTokenItemIds(item) {
            var ids = tokenItemRowIds(item);
            if (ids.length) return ids;
            if (item.atomic_id !== undefined && item.atomic_id !== null) return [item.atomic_id];
            return visualExportRowIds(item);
        }
        function visualExportRowIds(item) {
            if (item.visual_idx === undefined || item.visual_idx === null) return [];
            var token = findTokenDataByVisualIdx(Number(item.visual_idx));
            return token ? (token.atomic_row_ids || token.row_ids || []) : [];
        }
        function activeExportRows(items) {
            var rows = [];
            items.forEach(function(item) {
                exportTokenItemIds(item).forEach(function(id) { appendExportRowId(rows,id); });
            });
            return rows;
        }
        function appendExportTokenOrder(orders,item) {
            var value = item.token_order;
            if (value === undefined || value === null || String(value).trim() === '') return;
            if (orders.indexOf(value) === -1) orders.push(value);
        }
        function exportSelection(trList) {
            var items = getVisibleActiveTokenSelections();
            var active = activeExportRows(items);
            var scoped = items.length > 0 && active.length > 0 && active.some(function(id) {
                return selectedRowIdsMap.hasOwnProperty(String(id));
            });
            var orders = [];
            if (scoped) items.forEach(function(item) { appendExportTokenOrder(orders,item); });
            else orders = getSelectedTokenOrdersArray();
            return {rows:scoped ? active : selectedExportRows(trList),orders:orders,scoped:scoped};
        }
        function filterExportScope(selection,card) {
            if (!card || !(card.sentence_idx > 0) || !card.words) return selection;
            var rowIds = activeExportCardRowIds(card), orders = {};
            card.words.forEach(function(word) {
                if (word.token_order !== undefined && word.token_order !== null) orders[String(word.token_order)] = true;
            });
            selection.rows = selection.rows.filter(function(id) { return rowIds.hasOwnProperty(String(id)); });
            selection.orders = selection.orders.filter(function(order) { return orders.hasOwnProperty(String(order)); });
            return selection;
        }
        function exportSelectionTargets(selection,card,trList) {
            return selection.scoped ? collectTokenExportTargets(card,trList) : collectRowExportTargets(card,trList,selection.rows);
        }
        function exportSelectionPayload(selection,targets) {
            if (!selection.rows.length && !selection.orders.length && !targets.length) {
                throw {skipped:true,message:'Please select rows to export.'};
            }
            var payload = {row_ids:selection.rows,selected_row_ids:selection.rows,token_orders:selection.orders};
            if (targets.length) payload.target_coordinates = targets;
            return payload;
        }
        function captureMainExport() {
            var trList = tableRows || document.querySelectorAll('#lemma-table tbody tr[data-row-id]');
            var card = window.WorkspaceTabs ? window.WorkspaceTabs.getActiveCard() : null;
            var selection = filterExportScope(exportSelection(trList),card);
            var payload = exportSelectionPayload(selection,exportSelectionTargets(selection,card,trList));
            if (card && Number(card.sentence_idx) === 0) payload.overview = true;
            return payload;
        }
        window.onSendToAnkiClick = function() {
            if (!workspaceCommandsReady()) return Promise.resolve();
            if (exportOperation.blocked()) return exportOperation.repeat();
            if (isServerDisabled()) {
                window.showToast('Action unavailable: server interaction is disabled','warning');
                return Promise.resolve();
            }
            if (typeof fetch === 'undefined') {
                window.showToast('Export unavailable in this environment.','warning');
                return Promise.resolve();
            }
            if (window.commitActiveEdit) window.commitActiveEdit();
            return startExport('/session/export',false);
        };

        window.onHandToolClick = function() {
            var newMode = !window.__persistentSelectableMode;
            window.setSelectableTextMode(newMode, newMode);
            var handBtn = (document.getElementById('kw-btn-hand-tool'));
            if (handBtn) {
                if (newMode) handBtn.classList.add('active');
                else handBtn.classList.remove('active');
            }
            window.showToast(newMode ? "Text selection mode active" : "Hand tool / Table interaction active", "info", 1500);
        };

        window.onDeleteClick = function() {
            if (!workspaceCommandsReady()) return;
            var rows = getSelectedRowsArray();
            if (!rows.length) {
                window.showToast("Please select rows to delete.", "warning");
                return;
            }
            try {
                window.deleteSelectedRows();
            } catch (err) {
                if (err instanceof TypeError || err instanceof ReferenceError || err instanceof SyntaxError) throw err;
                window.showToast("Delete failed: " + formatErrorWithTrace(err,'Operation failed'), "error");
                return;
            }
            updateToolbarState();
            window.showToast("Deleted " + rows.length + " rows (Ctrl+Z to undo)", "info", 2000);
        };

        var LANGUAGE_NAME_MAP = {
            "en": "English",
            "de": "German",
            "ru": "Russian",
            "fr": "French",
            "es": "Spanish",
            "it": "Italian",
            "zh": "Chinese",
            "ja": "Japanese",
            "pt": "Portuguese",
            "nl": "Dutch",
            "pl": "Polish",
            "uk": "Ukrainian"
        };

        /** @param {string} code */
        function getLanguageName(code) {
            if (!code) return "";
            return LANGUAGE_NAME_MAP[code.toLowerCase()] || code.toUpperCase();
        }

        function getTheme() {
            if (document.body && document.body.classList) {
                if (document.body.classList.contains('theme-light')) return 'light';
                if (document.body.classList.contains('theme-white')) return 'white';
            }
            return 'dark';
        }

        function getTextMode() {
            var el = document.getElementById('text-mode');
            return el ? (el.textContent || el.innerText || 'single').trim() : 'single';
        }

        window.showLanguageVerificationModal = function(info) {
            info = info || {};
            var detCode = info.detected_language || "";
            var expCode = info.expected_language || getSessionLang() || "";
            var detName = info.detected_name || getLanguageName(detCode) || (detCode ? detCode.toUpperCase() : "");
            var expName = info.expected_name || getLanguageName(expCode) || (expCode ? expCode.toUpperCase() : "");
            var detCodeDisplay = info.detected_name ? detCode : detCode.toUpperCase();
            var expCodeDisplay = info.expected_name ? expCode : expCode.toUpperCase();
            var detLabel = detName + (detCodeDisplay ? " (" + detCodeDisplay + ")" : "");
            var expLabel = expName + (expCodeDisplay ? " (" + expCodeDisplay + ")" : "");
            var promptMsg = "The text appears to be " + detLabel + ", but the active profile is " + expLabel + ".\n\nSwitch language to " + detName + "?";

            var modal = document.getElementById('kw-lang-modal');
            var bodyEl = document.getElementById('kw-lang-modal-body');
            if (bodyEl) bodyEl.textContent = promptMsg;
            if (modal) {
                modal.style.display = 'flex';
                window.__langMismatchInfo = info;
                var yesBtn = (document.getElementById('kw-btn-lang-yes'));
                if (yesBtn) yesBtn.focus();
            }
        };

        window.hideLanguageVerificationModal = function() {
            var modal = document.getElementById('kw-lang-modal');
            if (modal) modal.style.display = 'none';
        };

        /** @param {boolean} loading */
        function setLangModalLoading(loading) {
            var yesBtn = (document.getElementById('kw-btn-lang-yes'));
            var noBtn = (document.getElementById('kw-btn-lang-no'));
            var cancelBtn = (document.getElementById('kw-btn-lang-cancel'));
            if (yesBtn) yesBtn.disabled = !!loading;
            if (noBtn) noBtn.disabled = !!loading;
            if (cancelBtn) cancelBtn.disabled = !!loading;
            if (loading) {
                var bodyEl = document.getElementById('kw-lang-modal-body');
                var prevErr = bodyEl ? bodyEl.querySelector('.kw-lang-modal-error') : null;
                if (prevErr && prevErr.parentNode) prevErr.parentNode.removeChild(prevErr);
            }
        }

        /** @param {string|Array<string|ChildSession>} children */
        function childSessionZid(path) {
            if (typeof path !== 'string') throw new Error('Invalid child session path');
            var filename = path.replace(/\\/g, '/').split('/').pop();
            var match = filename.match(/^(\d{14})(?:[-.]|$)/);
            if (!match) throw new Error('Missing child session identity in filename');
            return match[1];
        }

        function extractChildSessions(children) {
             var results = [];
            if (!children) return results;
            if (typeof children === 'string') {
                try { children = JSON.parse(children); } catch(e) { console.error('[extractChildSessions] Failed to parse children JSON:', e); return results; }
            }
            if (!children || !Array.isArray(children)) return results;
            var curSeq = null;
            for (var i = 0; i < children.length; i++) {
                var item = children[i];
                if (typeof item === 'string') {
                    if (item === '--seq-num' && i + 1 < children.length) {
                        var sequenceArgument = children[i + 1];
                        if (typeof sequenceArgument !== 'string') throw new Error('Invalid child --seq-num argument');
                        curSeq = sequenceArgument;
                        i++;
                    } else if (item === '--restore' && i + 1 < children.length) {
                        var curTsv = children[i + 1];
                        i++;
                        if (typeof curTsv === 'string' && curTsv) {
                            results.push({ zid: childSessionZid(curTsv), seq_num: curSeq || '1' });
                            curSeq = null;
                        }
                    } else {
                        results.push({ zid: childSessionZid(item), seq_num: '1' });
                    }
                } else if (typeof item === 'object' && item !== null) {
                    var z = item.zid || item.session_zid;
                    if (z) {
                        if (!/^\d{14}$/.test(String(z))) throw new Error('Invalid child session identity');
                        results.push({ zid: z, seq_num: item.seq_num || '1' });
                    }
                }
            }
            return results;
        }

        function getWebTabMode() {
            return getDeliveryMode() === 'container' ? 'container' : 'tabs';
        }

        /** @param {ChildSession[]} children */
        function spawnChildTabs(children) {
            if (isServerDisabled()) return;
            if (getDeliveryMode() === 'container') {
                return;
            }
            var childSessions = extractChildSessions(children);
            if (!childSessions || childSessions.length === 0) return;
            var tok = getApiToken();
            var urls = [];
            for (var i = 0; i < childSessions.length; i++) {
                var c = childSessions[i];
                var childUrl = resolveBackendUrl('/session/render?session_zid=' + encodeURIComponent(c.zid) + '&seq_num=' + encodeURIComponent(c.seq_num) + '&bypass_lang_check=true');
                urls.push(childUrl);
            }
            if (urls.length === 0) return;

            var fallbackOpen = function() {
                for (var j = 0; j < urls.length; j++) {
                    try {
                        window.open(urls[j], '_blank');
                    } catch(e) {
                        console.error("Failed spawning child tab", e);
                    }
                }
            };

            if (typeof fetch !== 'undefined') {
                var headers = { 'Content-Type': 'application/json' };
                if (tok) headers['X-API-Token'] = tok;
                var bodyPayload = { urls: urls, children: childSessions };
                fetch(resolveBackendUrl('/api/v1/spawn-tabs'), {
                    method: 'POST',
                    headers: headers,
                    body: JSON.stringify(bodyPayload)
                })
                .then(function(res) {
                    if (res.status === 401 || res.status === 403) {
                        console.warn("Server spawn-tabs rejected authentication (" + res.status + "); not opening tabs");
                        return;
                    }
                    if (!res.ok) {
                        fallbackOpen();
                    }
                })
                .catch(function(e) {
                    console.warn("Server spawn-tabs failed, falling back to window.open", e);
                    fallbackOpen();
                });
            } else {
                fallbackOpen();
            }
        }

        /* WorkspaceTabs component dynamically bundled from web/js/components/WorkspaceTabs.js */
        /* WorkspaceTabs loaded from WorkspaceTabs.js */

        function isCommittedLanguage(data, language) {
            return data.ok === true && data.persisted === true && data.language === language &&
                typeof data.revision === 'number' && data.revision > 0 && Math.floor(data.revision) === data.revision;
        }
        function requireLanguageCommit(response, language) {
            if (!response.ok) throw new Error('Language preference save failed (HTTP ' + response.status + ')');
            return response.json().then(function(raw) {
                var data = raw.data || raw;
                if (!data || !isCommittedLanguage(data, language)) throw new Error('Language preference was not acknowledged as committed');
            });
        }
        function renderWithCommittedLanguage(language, renderPayload, headers) {
            return fetch(resolveBackendUrl('/api/v1/set-language'), {
                method: 'POST', headers: headers, body: JSON.stringify({language: language})
            }).then(function(response) {
                return requireLanguageCommit(response, language);
            }).then(function() {
                return fetch(resolveBackendUrl('/api/v1/render'), {
                    method: 'POST', headers: headers, body: JSON.stringify(renderPayload)
                });
            });
        }
        function decodeBase64Utf8(b64) {
            var binary = atob(b64);
            var bytes = new Uint8Array(binary.length);
            for (var i = 0; i < binary.length; i++) {
                bytes[i] = binary.charCodeAt(i);
            }
            if (typeof TextDecoder === 'function') {
                return new TextDecoder('utf-8').decode(bytes);
            }
            var hex = '';
            for (var j = 0; j < bytes.length; j++) {
                hex += '%' + ('00' + bytes[j].toString(16)).slice(-2);
            }
            return decodeURIComponent(hex);
        }
        function showLangModalError(message) {
            var bodyEl = document.getElementById('kw-lang-modal-body');
            if (bodyEl) {
                var errEl = bodyEl.querySelector('.kw-lang-modal-error');
                if (!errEl) {
                    errEl = document.createElement('div');
                    errEl.className = 'kw-lang-modal-error';
                    errEl.setAttribute('data-testid', 'kw-lang-modal-error');
                    errEl.setAttribute('role', 'alert');
                    bodyEl.appendChild(errEl);
                }
                errEl.textContent = String(message || 'Render failed');
            }
            if (typeof window.showToast === 'function') {
                window.showToast(String(message || 'Render failed'), 'error');
            }
        }
        window.onLangYes = function() {
            var yesBtn = (document.getElementById('kw-btn-lang-yes'));
            if (yesBtn && yesBtn.disabled) return;
            if (isServerDisabled()) {
                window.showToast("Action unavailable: server interaction is disabled", "warning");
                return;
            }

            var info = window.__langMismatchInfo || {};
            var detLang = info.detected_language;
            if (!detLang) {
                window.hideLanguageVerificationModal();
                return;
            }
            var sZid = getSessionZid() || info.session_zid || "";
            var srcContainer = document.getElementById('source-container');
            var srcText = info.text || info.source_text || (srcContainer ? (srcContainer.textContent || srcContainer.innerText || "") : "");
            var detName = info.detected_name || getLanguageName(detLang) || detLang;
            var effMode = getTextMode();
            var tok = getApiToken();

            var cardTsv = "";
            var tsvPathEl = document.getElementById('tsv-path');
            if (tsvPathEl) {
                var fullPath = (tsvPathEl.textContent || tsvPathEl.innerText || '').trim();
                cardTsv = fullPath.split(/[/\\\\]/).pop() || '';
                if (cardTsv && sZid && detLang) {
                    cardTsv = cardTsv.replace(new RegExp('\\.[a-z]{2}\\.tsv$', 'i'), '.' + detLang + '.tsv');
                }
            }
            if (!cardTsv && sZid && detLang) {
                cardTsv = sZid + '.' + detLang + '.tsv';
            }
            window.projectRewordTitle(cardTsv ? ("Kardenwort - " + detLang + " (" + effMode + ") - " + cardTsv + " - Ready") : ("Kardenwort - " + detLang + " (" + effMode + ") - Ready"));
            window.showToast("Switching language to " + detName + "...", "info");
            setLangModalLoading(true);

            if (typeof fetch !== 'undefined') {
                var headers = { 'Content-Type': 'application/json' };
                if (tok) headers['X-API-Token'] = tok;

                var renderPayload = {
                    session_zid: sZid,
                    zid: sZid,
                    language: detLang,
                    text: srcText,
                    bypass_lang_check: true,
                    theme: getTheme(),
                    text_mode: effMode
                };

                renderWithCommittedLanguage(detLang, renderPayload, headers)
                .then(function(res) {
                    return readJsonResponse(res, 'Language switch failed');
                })
                .then(function(resObj) {
                    setLangModalLoading(false);
                    if (resObj && resObj.ok) {
                        window.hideLanguageVerificationModal();
                        if (resObj.data) {
                            var payload = resObj.data.data || resObj.data;
                            var childrenList = payload.children || [];
                            if (childrenList && childrenList.length > 0) {
                                spawnChildTabs(childrenList);
                            }
                            var html = payload.html || (payload.html_b64 ? decodeBase64Utf8(payload.html_b64) : null);
                            if (html) {
                                document.open();
                                document.write(html);
                                document.close();
                                return;
                            }
                        }
                        window.location.href = resolveBackendUrl('/session/render?session_zid=' + encodeURIComponent(sZid) + '&language=' + encodeURIComponent(detLang || '') + '&bypass_lang_check=true');
                        return;
                    }
                    showLangModalError("Language switch failed: " + formatErrorWithTrace((resObj && resObj.data) || resObj, 'Language switch failed'));
                })
                .catch(function(err) {
                    setLangModalLoading(false);
                    showLangModalError("Language switch failed: " + (err instanceof Error ? err.message : String(err)));
                });
            } else {
                setLangModalLoading(false);
                window.hideLanguageVerificationModal();
                window.location.href = resolveBackendUrl('/session/render?session_zid=' + encodeURIComponent(sZid) + '&language=' + encodeURIComponent(detLang || '') + '&bypass_lang_check=true');
            }
        };

        window.onLangNo = function() {
            var noBtn = (document.getElementById('kw-btn-lang-no'));
            if (noBtn && noBtn.disabled) return;
            if (isServerDisabled()) {
                window.showToast("Action unavailable: server interaction is disabled", "warning");
                return;
            }

            var info = window.__langMismatchInfo || {};
            var expLang = info.expected_language || getSessionLang() || "en";
            var sZid = getSessionZid() || info.session_zid || "";
            var srcContainer = document.getElementById('source-container');
            var srcText = info.text || info.source_text || (srcContainer ? (srcContainer.textContent || srcContainer.innerText || "") : "");
            var expName = info.expected_name || getLanguageName(expLang) || expLang;
            var effMode = getTextMode();
            var tok = getApiToken();

            var cardTsv = "";
            var tsvPathEl = document.getElementById('tsv-path');
            if (tsvPathEl) {
                var fullPath = (tsvPathEl.textContent || tsvPathEl.innerText || '').trim();
                cardTsv = fullPath.split(/[/\\\\]/).pop() || '';
            }
            if (!cardTsv && sZid && expLang) {
                cardTsv = sZid + '.' + expLang + '.tsv';
            }
            window.projectRewordTitle(cardTsv ? ("Kardenwort - " + expLang + " (" + effMode + ") - " + cardTsv + " - Ready") : ("Kardenwort - " + expLang + " (" + effMode + ") - Ready"));
            window.showToast("Processing in " + expName + "...", "info");
            setLangModalLoading(true);

            if (typeof fetch !== 'undefined') {
                var headers = { 'Content-Type': 'application/json' };
                if (tok) headers['X-API-Token'] = tok;

                var renderPayload = {
                    session_zid: sZid,
                    zid: sZid,
                    language: expLang,
                    text: srcText,
                    bypass_lang_check: true,
                    theme: getTheme(),
                    text_mode: effMode
                };

                fetch(resolveBackendUrl('/api/v1/render'), {
                    method: 'POST',
                    headers: headers,
                    body: JSON.stringify(renderPayload)
                })
                .then(function(res) {
                    return readJsonResponse(res, 'Render failed');
                })
                .then(function(resObj) {
                    setLangModalLoading(false);
                    if (resObj.ok && resObj.data) {
                        window.hideLanguageVerificationModal();
                        var payload = resObj.data.data || resObj.data;
                        var childrenList = payload.children || [];
                        if (childrenList && childrenList.length > 0) {
                            spawnChildTabs(childrenList);
                        }
                        var html = payload.html || (payload.html_b64 ? decodeBase64Utf8(payload.html_b64) : null);
                        if (html) {
                            document.open();
                            document.write(html);
                            document.close();
                            return;
                        }
                        return;
                    }
                    showLangModalError("Render failed: " + formatErrorWithTrace(resObj.data || resObj, 'Render failed'));
                })
                .catch(function(err) {
                    setLangModalLoading(false);
                    showLangModalError("Render failed: " + (err instanceof Error ? err.message : String(err)));
                });
            } else {
                setLangModalLoading(false);
                window.hideLanguageVerificationModal();
                window.location.href = resolveBackendUrl('/session/render?session_zid=' + encodeURIComponent(sZid) + '&language=' + encodeURIComponent(expLang) + '&bypass_lang_check=true');
            }
        };

        window.onLangCancel = function() {
            window.hideLanguageVerificationModal();
            window.showToast("Language verification cancelled.", "info");
        };

        /** @param {boolean} active */
        function captureClientView() {
            return {active_card: window.WorkspaceTabs.getActiveTabSeq(),
                active_tokens: JSON.parse(JSON.stringify(window.AppState.activeTokenSelections || []))};
        }
        function projectCommittedPreference(key, value) {
            window.__CONFIG__[key] = value;
            var projections = {highlight_same_lemma: setHighlightSameLemma, filter_selected_only: setFilterSelectedOnly};
            if (projections[key]) projections[key](value, false);
        }
        function viewCardAvailable(cards, activeCard) {
            return (cards.length === 0 && activeCard === 1) || cards.some(function(card) { return card.seq_num === activeCard; });
        }
        function applyRestoredView(view, available) {
            if (view.revision > 0) window.WorkspaceTabs.switchToTab(available ? view.active_card : 1, true);
            var restored = available ? window.SqliteState.restoreOccurrences(view.active_tokens, tokenMap) : [];
            window.AppState.restoredActiveTokens = restored;
            restoreActiveTokenFocus();
            if (getVisibleActiveTokenSelections().length > 0) hasInteractiveFocus = true;
            syncSelectionsToCardsAndState(); updateRowStyles(); updateBidirectionalHighlights();
            return restored;
        }
        function restoreClientView(view) {
            var available = viewCardAvailable(window.WorkspaceTabs.getCards(), view.active_card);
            window.AppState.legacyViewImported = Boolean(view && view.legacy_imported);
            var restored = applyRestoredView(view, available);
            var reconcile = !available || restored.length !== view.active_tokens.length;
            if (view.cleared || reconcile) {
                window.showToast('Unavailable view focus was cleared', 'warning');
            }
            return reconcile;
        }
        var preferenceButtons = {
            highlight_same_lemma: 'kw-btn-same-lemma', filter_selected_only: 'kw-btn-filter-selected'
        };
        function projectPreferenceFeedback(key, phase) {
            var button = document.getElementById(preferenceButtons[key]);
            if (button) {
                button.setAttribute('data-preference-state', phase);
                button.setAttribute('aria-busy', String(phase === 'pending'));
                var title = button.getAttribute('data-preference-title') || button.title;
                button.setAttribute('data-preference-title', title);
                button.title = {pending: 'Saving preference...', failed: 'Preference not saved. Toggle again to retry.'}[phase] || title;
            }
        }
        function projectPreferenceStatus(key, phase, value, error) {
            if (phase === 'saved') stateClient.projectPreference(key);
            projectPreferenceFeedback(key, phase);
            if (phase === 'failed') window.showToast('Preference not saved: ' + error.message, 'error');
        }
        var stateClient;
        function requireStatePayload(result) {
            var payload = result.data || {};
            var data = payload.data || payload;
            if (!result.ok || data.ok !== true) {
                var error = new Error(formatErrorWithTrace(result,'SQLite state was not acknowledged'));
                error.current = data.current;
                throw error;
            }
            return data;
        }
        function stateRequest(path, body, method, signal) {
            return fetch(resolveBackendUrl(path), {method: method || 'POST', signal: signal,
                headers: {'Content-Type': 'application/json', 'X-API-Token': getApiToken()},
                body: JSON.stringify(body)}).then(function(response) {
                return readJsonResponse(response, 'SQLite state was not acknowledged').then(requireStatePayload);
            });
        }
        function sendPreference(key, value, generation) {
            if (isServerDisabled()) return Promise.reject(new Error('Backend is unavailable'));
            return stateClient.sendPreference(key, value, generation);
        }
        var preferenceCommands = window.PreferenceCommands.create(sendPreference, projectPreferenceStatus);
        function persistPreference(key, value) {
            return preferenceCommands.submit(key, value);
        }

        function projectPreferenceClass(elementId, className, active) {
            var element = document.getElementById(elementId);
            if (!element) return;
            if (active) addClass(element, className);
            else removeClass(element, className);
        }

        function setHighlightSameLemma(active, persist) {
            if (persist !== false && !workspaceCommandsReady()) return false;
            projectPreferenceValue('highlight_same_lemma', 'TOGGLE_HIGHLIGHT_SAME_LEMMA', 'highlightSameLemma', active);
            projectPreferenceClass('kw-btn-same-lemma', 'active', active);
            if (typeof updateBidirectionalHighlights === 'function') {
                updateBidirectionalHighlights();
            }
            if (persist !== false) persistPreference('highlight_same_lemma', !!active);
            return true;
        }
        window.setHighlightSameLemma = setHighlightSameLemma;

        function nextPreferenceToggle(key, current) {
            var retry = preferenceCommands.retryValue(key);
            return retry === undefined ? !current : retry;
        }

        function toggleHighlightSameLemma() {
            var cur = (window.AppState && window.AppState.highlightSameLemma) ? true : false;
            var next = nextPreferenceToggle('highlight_same_lemma', cur);
            if (setHighlightSameLemma(next) && !isServerDisabled() && typeof window.showToast === 'function') {
                window.showToast(next ? "Lemma highlighting enabled" : "Lemma highlighting disabled", "info");
            }
        }
        window.toggleHighlightSameLemma = toggleHighlightSameLemma;

        var btnSameLemma = (document.getElementById('kw-btn-same-lemma'));
        if (btnSameLemma) {
            if (window.AppState && window.AppState.highlightSameLemma) {
                addClass(btnSameLemma, 'active');
            } else {
                removeClass(btnSameLemma, 'active');
            }
            if (!btnSameLemma.__kw_bound) {
                btnSameLemma.__kw_bound = true;
                addEvent(btnSameLemma, 'click', function() {
                    toggleHighlightSameLemma();
                });
            }
        }

        /** @param {boolean} active */
        function setFilterSelectedOnly(active, persist) {
            if (persist !== false && !workspaceCommandsReady()) return false;
            if (!active) document.documentElement.style.minHeight = '';
            projectPreferenceValue('filter_selected_only', 'TOGGLE_FILTER_SELECTED', 'filterSelectedOnly', active);
            projectPreferenceClass('lemma-table', 'kw-filter-selected-only', active);
            projectPreferenceClass('kw-btn-filter-selected', 'btn-filter-active', active);
            if (typeof updateEmptySelectionState === 'function') {
                updateEmptySelectionState();
            }
            if (persist !== false) persistPreference('filter_selected_only', !!active);
            return true;
        }
        window.setFilterSelectedOnly = setFilterSelectedOnly;

        function projectPreferenceValue(key, action, property, active) {
            if (window.AppStore) window.AppStore.dispatch({type: action, payload: !!active});
            if (window.AppState) window.AppState[property] = !!active;
            if (window.__CONFIG__) window.__CONFIG__[key] = !!active;
        }

        function toggleFilterSelectedOnly() {
            var cur = (window.AppState && window.AppState.filterSelectedOnly) ? true : false;
            var next = nextPreferenceToggle('filter_selected_only', cur);
            if (setFilterSelectedOnly(next) && !isServerDisabled() && typeof window.showToast === 'function') {
                window.showToast(next ? "Selected rows filter enabled" : "Selected rows filter disabled", "info");
            }
        }
        window.toggleFilterSelectedOnly = toggleFilterSelectedOnly;

        var btnFilterSelected = (document.getElementById('kw-btn-filter-selected'));
        if (btnFilterSelected) {
            if (window.AppState && window.AppState.filterSelectedOnly) {
                addClass(btnFilterSelected, 'btn-filter-active');
                var lemmaTable = document.getElementById('lemma-table');
                if (lemmaTable) {
                    addClass(lemmaTable, 'kw-filter-selected-only');
                }
                if (typeof updateEmptySelectionState === 'function') {
                    updateEmptySelectionState();
                }
            } else {
                removeClass(btnFilterSelected, 'btn-filter-active');
            }
            if (!btnFilterSelected.__kw_bound) {
                btnFilterSelected.__kw_bound = true;
                addEvent(btnFilterSelected, 'click', function() {
                    toggleFilterSelectedOnly();
                });
            }
        }

        addEvent(document, 'click', /** @param {MouseEvent} e */ function(e) {
            e = (e || window.event);
            var target = (e.target || e.srcElement);
            if (target && (target.id === 'kw-btn-empty-clear-filter' || (target.closest && target.closest('#kw-btn-empty-clear-filter')))) {
                if (typeof window.setFilterSelectedOnly === 'function') {
                    window.setFilterSelectedOnly(false);
                }
            }
        });

        if (typeof wireActionToolbar === 'function') {
            wireActionToolbar();
        } else if (typeof window.wireActionToolbar === 'function') {
            window.wireActionToolbar();
        }

        addEvent(document, 'keydown', function(e) {
            e = (e || window.event);
            var target = (e.target || e.srcElement);
            var isInput = target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA');

            var langModal = document.getElementById('kw-lang-modal');
            var isModalOpen = langModal && langModal.style.display !== 'none' && !langModal.classList.contains('hidden');
            if (isModalOpen) {
                if (e.key === 'Escape' || e.keyCode === 27) {
                    if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                    window.onLangCancel();
                    return false;
                }
                if (e.key === 'Enter' || e.keyCode === 13) {
                    var focused = document.activeElement;
                    if (focused === document.getElementById('kw-btn-lang-no')) {
                        if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                        window.onLangNo();
                        return false;
                    } else if (focused === document.getElementById('kw-btn-lang-cancel')) {
                        if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                        window.onLangCancel();
                        return false;
                    } else {
                        if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                        window.onLangYes();
                        return false;
                    }
                }
            }

            // Ctrl+1 through Ctrl+9 or Alt+1 through Alt+9: Switch workspace tab
            if (!isInput && (e.ctrlKey || e.altKey || e.metaKey)) {
                var digit = -1;
                if (e.key >= '1' && e.key <= '9') {
                    digit = parseInt(String(e.key), 10);
                } else if (e.keyCode >= 49 && e.keyCode <= 57) {
                    digit = e.keyCode - 48;
                }
                if (digit !== -1 && window.WorkspaceTabs) {
                    var allCards = window.WorkspaceTabs.getCards();
                    if (allCards && allCards.length >= digit) {
                        if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                        window.WorkspaceTabs.switchToTab(digit);
                        return false;
                    }
                }
            }

            // Ctrl+PageDown / Ctrl+] -> Next tab, Ctrl+PageUp / Ctrl+[ -> Prev tab
            if (!isInput && (e.ctrlKey || e.metaKey)) {
                if (e.key === 'PageDown' || e.keyCode === 34 || e.key === ']' || e.keyCode === 221) {
                    if (window.WorkspaceTabs && window.WorkspaceTabs.getCards().length > 1) {
                        if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                        window.WorkspaceTabs.nextTab();
                        return false;
                    }
                }
                if (e.key === 'PageUp' || e.keyCode === 33 || e.key === '[' || e.keyCode === 219) {
                    if (window.WorkspaceTabs && window.WorkspaceTabs.getCards().length > 1) {
                        if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                        window.WorkspaceTabs.prevTab();
                        return false;
                    }
                }
            }

            // Non-input [ / ] quick tab cycling
            if (!isInput && !e.ctrlKey && !e.altKey && !e.metaKey) {
                if (e.key === ']' || e.keyCode === 221) {
                    if (window.WorkspaceTabs && window.WorkspaceTabs.getCards().length > 1) {
                        if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                        window.WorkspaceTabs.nextTab();
                        return false;
                    }
                }
                if (e.key === '[' || e.keyCode === 219) {
                    if (window.WorkspaceTabs && window.WorkspaceTabs.getCards().length > 1) {
                        if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                        window.WorkspaceTabs.prevTab();
                        return false;
                    }
                }
            }

            // Delete key -> Delete selected rows when not typing in input
            if ((e.key === 'Delete' || e.keyCode === 46) && !isInput) {
                if (getSelectedRowsArray().length > 0) {
                    if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                    window.onDeleteClick();
                    return false;
                }
            }

            // Ctrl+Z -> Undo (when not in input)
            if ((e.ctrlKey || e.metaKey) && !e.shiftKey && (e.key === 'z' || e.keyCode === 90) && !isInput) {
                if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                window.undo();
                updateToolbarState();
                return false;
            }

            // Ctrl+Y or Ctrl+Shift+Z -> Redo (when not in input)
            if (((e.ctrlKey || e.metaKey) && (e.key === 'y' || e.keyCode === 89) || ((e.ctrlKey || e.metaKey) && e.shiftKey && (e.key === 'z' || e.keyCode === 90))) && !isInput) {
                if (e.preventDefault) { e.preventDefault(); } else { e.returnValue = false; }
                window.redo();
                updateToolbarState();
                return false;
            }
        });

        var mismatchScript = document.getElementById('mismatch-info');
        if (mismatchScript) {
            try {
                var mData = JSON.parse(mismatchScript.textContent || mismatchScript.innerText || 'null');
                if (mData && (mData.is_mismatch || mData.detected_language)) {
                    window.showLanguageVerificationModal(mData);
                }
            } catch(e) {
                console.error('[Bootstrap] Failed to parse #mismatch-info JSON:', e);
            }
        }

         (['onRewordClick']).forEach(function(name) {
            var command = window[name];
            if (typeof command !== 'function') return;
            window[name] = function() {
                if (!workspaceCommandsReady()) return Promise.resolve();
                var args = arguments;
                return window.flushPendingSaves().then(function() {
                    return command.apply(window,  (Array.prototype.slice.call(args)));
                }).catch(function(err) {
                    window.showToast('Save failed; action stopped: ' + formatErrorWithTrace(err, 'Network error'), 'error');
                });
            };
        });

        window.onSelectedClick = window.onRewordClick;
        var bootstrapScript = document.getElementById('kardenwort-bootstrap');
        if (bootstrapScript) {
            try {
                var bData = JSON.parse(bootstrapScript.textContent || bootstrapScript.innerText || '{}');
                if (bData && typeof bData === 'object') {
                    window.__CONFIG__ = window.__CONFIG__ || bData.ui_config || {};
                    window.AppState = window.AppState || {rows: {}, selectedOccurrences: {}, overviewSelections: {}, activeTokenSelections: []};
                    window.AppState.config = window.__CONFIG__;
                    window.AppState.bootstrap = bData;
                    if (bData.sentence_cards) {
                        window.AppState.sentenceCards = bData.sentence_cards;
                        window.AppState.sentence_cards = bData.sentence_cards;
                    }
                }
            } catch(e) {
                console.error('[Bootstrap] Failed to parse #kardenwort-bootstrap JSON:', e);
                throw e;
            }
        }

        updateToolbarState();

        if (window.WorkspaceTabs) {
            try {
                window.WorkspaceTabs.init();
            } catch(e) {
                console.error('[Init] WorkspaceTabs initialization failed:', e);
                throw e;
            }
        }

        if (window.rebindMVPBookmarks) {
            window.rebindMVPBookmarks();
        }
        stateClient = window.SqliteState.create({ui: window.__CONFIG__ || {}, zid: getSessionZid(), send: stateRequest,
            connected: hasConnectedTransport(),
            draft: !!(bData && bData.mismatch_info && bData.mismatch_info.is_mismatch),
            current: preferenceCommands.current, unresolved: preferenceCommands.unresolved,
            present: window.WorkspacePresentation && window.WorkspacePresentation.project,
            failure: function(error) { window.showToast('View state not saved: '+error.message, 'error'); },
            project: projectCommittedPreference, capture: captureClientView, restore: restoreClientView});
        window.receivePreferenceSnapshot = stateClient.receive;
        window.saveClientView = stateClient.save;
        if (window.WorkspacePresentation && window.__CONFIG__ && window.__CONFIG__.state_authority === 'sqlite' &&
            window.__CONFIG__.client_view_enabled !== false && !(bData && bData.mismatch_info && bData.mismatch_info.is_mismatch)) {
            window.WorkspacePresentation.bind(stateClient);
        }
        function canReconcileRestoredTokens() {
            if (!window.__CONFIG__ || window.__CONFIG__.state_authority !== 'sqlite') return false;
            if (window.AppState && window.AppState.legacyViewImported) return false;
            var active = window.AppState && window.AppState.activeTokenSelections;
            return Array.isArray(active) && active.length > 0 && !isServerDisabled() && hasConnectedTransport();
        }
        function reconcileRestoredActiveTokens() {
            if (!canReconcileRestoredTokens()) return Promise.resolve();
            var sessionZid = getSessionZid();
            if (!sessionZid) return Promise.resolve();
            return readSharedSelections({ session: sessionZid }).then(function(membership) {
                window.applySharedSelection(membership, { fromInitialSync: true });
            });
        }
        window.__stateReady = stateClient.start().then(reconcileRestoredActiveTokens);
        // Non-fatal observer: stateClient.start() already reports failures via visible banner/toast.
        window.__stateReady.then(undefined, function(err) { console.debug('[State] Initial state synchronization settled with error:', err); });
        if (window.__CONFIG__ && window.__CONFIG__.read_only_preview) {
            if (window.WorkspacePresentation && typeof window.WorkspacePresentation.project === 'function') {
                window.WorkspacePresentation.project('ready');
            } else {
                document.documentElement.setAttribute('data-workspace-phase', 'ready');
            }
            ['kw-btn-save', 'kw-btn-update', 'kw-btn-retext', 'kw-btn-reword', 'kw-btn-export', 'kw-btn-delete'].forEach(function(btnId) {
                var btn = document.getElementById(btnId);
                if (btn) btn.disabled = true;
            });
        }
        if (pendingHydrationError && typeof window.showToast === 'function') {
            var queuedHydrationError = pendingHydrationError;
            pendingHydrationError = null;
            window.showToast('Error: ' + queuedHydrationError, 'error');
        }
        probeInitialWorkspace();
        resumeMountedStream();
    }

    function disconnectStaleActionToolbarObserver(ownerInstanceId, toolbar) {
        var existing = window._kwActionToolbarResizeObserver;
        if (!existing) return false;
        var sameToolbar = window._kwActionToolbarObservedEl === toolbar;
        var sameOwner = window._kwActionToolbarInstanceId === ownerInstanceId;
        if (sameToolbar && sameOwner) return true;
        existing.disconnect();
        window._kwActionToolbarResizeObserver = null;
        window._kwActionToolbarObservedEl = null;
        window._kwActionToolbarInstanceId = null;
        return false;
    }

    function observeActionToolbarHeight(toolbar, ownerInstanceId) {
        if (typeof ResizeObserver !== 'function') return;
        if (disconnectStaleActionToolbarObserver(ownerInstanceId, toolbar)) return;
        var observer = new ResizeObserver(function() {
            if (ownerInstanceId && window.__deskInstanceId && ownerInstanceId !== window.__deskInstanceId) {
                observer.disconnect();
                return;
            }
            syncActionToolbarHeight();
        });
        observer.observe(toolbar);
        window._kwActionToolbarResizeObserver = observer;
        window._kwActionToolbarObservedEl = toolbar;
        window._kwActionToolbarInstanceId = ownerInstanceId;
    }

    function syncActionToolbarHeight() {
        var toolbar = document.getElementById('kw-action-toolbar');
        var root = document.documentElement;
        if (!toolbar || !root) return;
        observeActionToolbarHeight(toolbar, window.__deskInstanceId || 0);
        var heightPx = Math.max(50, Math.ceil(toolbar.getBoundingClientRect().height || 0));
        var nextVal = heightPx + 'px';
        if (root.style.getPropertyValue('--kw-action-toolbar-height') !== nextVal) {
            root.style.setProperty('--kw-action-toolbar-height', nextVal);
        }
    }
    window.syncActionToolbarHeight = syncActionToolbarHeight;

    function wheelScrollDelta(e) {
        var dy = Number(e.deltaY || 0);
        return dy !== 0 ? dy : Number(e.deltaX || 0);
    }

    function findScrollableCellAncestor(el) {
        while (el) {
            if (el.classList && el.classList.contains('scrollable-cell')) return el;
            el = el.parentElement;
        }
        return null;
    }

    /** @param {WheelEvent} e */
    function handleHorizontalScroll(e) {
        if (!e.shiftKey && !e.altKey) return;
        var delta = wheelScrollDelta(e);
        if (delta === 0) return;
        var target = findScrollableCellAncestor(e.target) || document.documentElement || document.body;
        target.scrollLeft += delta;
        if (e.preventDefault) e.preventDefault();
        return false;
    }
    if (document.addEventListener) {
        document.addEventListener('wheel', handleHorizontalScroll, { passive: false });
    }

    if (document.addEventListener) {
        document.addEventListener('DOMContentLoaded', function() {
            var didInit = !isInitialized;
            if (didInit) {
                init();
            }
            var hydrated = typeof hydrateSession === 'function' ? hydrateSession(false) : false;
            if (hydrated) {
                if (typeof window.rebindTableRows === 'function') {
                    window.rebindTableRows();
                }
                if (typeof window.rebindTokenSpans === 'function') {
                    window.rebindTokenSpans();
                }
            }
        }, false);
    }

    if (window.addEventListener) {
        window.addEventListener('DOMContentLoaded', init, false);
        window.addEventListener('load', init, false);
    } else if (window.attachEvent) {
        window.attachEvent('onload', init);
    } else {
        window.onload = init;
    }
    if (document.readyState === 'complete' || document.readyState === 'interactive') {
        init();
    }
})();
