
/**
 * @file LemmaTable.js
 * Shared domain shapes are documented once in ../types.js.
 * Autonomous JavaScript client component for rendering vocabulary table rows,
 * handling inline double-click cell editing, row selection, and audio triggers.
 */

(function () {
    // Adapt the supported matrix entry point to the canonical workspace row owner.
    function bootUiConfig(w) {
        var b = w.AppState && w.AppState.bootstrap;
        return (b && b.ui_config) || {};
    }

    function bootRoleFields(w) {
        var winCfg = (w && w.__CONFIG__) || {};
        if (winCfg.role_fields && typeof winCfg.role_fields === 'object') return winCfg.role_fields;
        var uiCfg = bootUiConfig(w);
        if (uiCfg.role_fields && typeof uiCfg.role_fields === 'object') return uiCfg.role_fields;
        var b = w.AppState && w.AppState.bootstrap;
        if (b && b.session_data && b.session_data.role_fields) return b.session_data.role_fields;
        return {};
    }

    function resolveColumnBinding(state, roleKey, cfgKey, defaultName) {
        var w = (typeof window !== 'undefined' ? window : {});
        var stRoles = (state && state.role_fields && typeof state.role_fields === 'object') ? state.role_fields : {};
        if (stRoles[roleKey]) return String(stRoles[roleKey]).trim();
        var globalRoles = bootRoleFields(w);
        if (globalRoles[roleKey]) return String(globalRoles[roleKey]).trim();
        var winCfg = w.__CONFIG__ || {};
        if (cfgKey && winCfg[cfgKey]) return String(winCfg[cfgKey]).trim();
        var uiCfg = bootUiConfig(w);
        if (cfgKey && uiCfg[cfgKey]) return String(uiCfg[cfgKey]).trim();
        return defaultName;
    }

    function resolveRoleColumns(state) {
        return {
            inflected: resolveColumnBinding(state, 'inflected', 'inflected_col_name', 'WordSourceInflectedForm'),
            lemma: resolveColumnBinding(state, 'lemma', 'lemma_col_name', 'WordSource'),
            word_translation: resolveColumnBinding(state, 'word_translation', 'trans_col_name', 'WordDestination'),
            ipa: resolveColumnBinding(state, 'ipa', 'ipa_col_name', 'WordSourceIPA'),
            morphology: resolveColumnBinding(state, 'morphology', 'morph_col_name', 'WordSourceMorphologyAI'),
            pos: resolveColumnBinding(state, 'pos', 'pos_col_name', 'WordSourcePOS'),
            gender: resolveColumnBinding(state, 'gender', 'gender_col_name', 'WordSourceGender'),
            sentence_index: resolveColumnBinding(state, 'sentence_index', 'sentence_index_col_name', 'SentenceSourceIndex'),
            token_order: resolveColumnBinding(state, 'token_order', 'token_order_col_name', 'TokenOrder')
        };
    }

    function findHeaderIndex(headers, expectedName, fallbackAliases) {
        if (!Array.isArray(headers)) return -1;
        var normExpected = expectedName ? String(expectedName).trim().toLowerCase() : '';
        if (normExpected) {
            for (var i = 0; i < headers.length; i++) {
                if (String(headers[i] || '').trim().toLowerCase() === normExpected) return i;
            }
        }
        if (Array.isArray(fallbackAliases)) {
            for (var a = 0; a < fallbackAliases.length; a++) {
                var normAlias = String(fallbackAliases[a] || '').trim().toLowerCase();
                if (!normAlias) continue;
                for (var j = 0; j < headers.length; j++) {
                    if (String(headers[j] || '').trim().toLowerCase() === normAlias) return j;
                }
            }
        }
        return -1;
    }

    function toBoolFlag(val) {
        if (typeof val !== 'string') return Boolean(val);
        var norm = val.trim().toLowerCase();
        return norm !== '' && norm !== 'false' && norm !== '0';
    }

    function resolveRmbConfig(w) {
        var bootCfg = bootUiConfig(w);
        var winCfg = w.__CONFIG__ || {};
        var enabled = (winCfg.audio_rmb_play !== undefined) ? winCfg.audio_rmb_play : bootCfg.audio_rmb_play;
        var rawSource = winCfg.audio_rmb_source || bootCfg.audio_rmb_source || 'word_translation';
        return { enabled: toBoolFlag(enabled), source: String(rawSource).trim().toLowerCase() };
    }

    function isPendingCell(cell) {
        if (!cell) return true;
        if (cell.getAttribute('data-pending') === 'true') return true;
        if (cell.classList && cell.classList.contains('skeleton-loader')) return true;
        return Boolean(cell.querySelector && cell.querySelector('.skeleton-loader, [data-pending="true"]'));
    }

    function isStoredFailureStandalone(value) {
        if (typeof value !== 'string') return false;
        var text = value.trim();
        if (!text) return false;
        if (text.indexOf('[FAILED]') === 0 || text.indexOf('[Error') === 0 || text.indexOf('[Translation Error') === 0) {
            return true;
        }
        return /^HTTP\s+429\s+Too\s+Many\s+Requests$/i.test(text) || /^Error\s+calling\s+[^\r\n]*\bHTTP\s+429\b[^\r\n]*$/i.test(text);
    }

    function isStoredTranslationFailure(value) {
        if (typeof window !== 'undefined' && typeof window.isStoredTranslationFailure === 'function') {
            return window.isStoredTranslationFailure(value);
        }
        return isStoredFailureStandalone(value);
    }

    function isUnfinishedTranslation(cell, raw) {
        if (typeof window !== 'undefined' && typeof window.isUnfinishedTranslationText === 'function') {
            return window.isUnfinishedTranslationText(cell, raw);
        }
        var text = typeof raw === 'string' ? raw.trim() : '';
        if (!text || text.indexOf('skeleton-loader') !== -1 || isStoredFailureStandalone(text)) return true;
        if (text.slice(-3) !== '...') return false;
        return !(cell && ((cell.hasAttribute && cell.hasAttribute('data-provenance')) || (cell.querySelector && cell.querySelector('[data-provenance]'))));
    }

    function sanitizeSpokenText(text) {
        if (typeof window !== 'undefined' && typeof window.sanitizeSpokenText === 'function') {
            return window.sanitizeSpokenText(text);
        }
        if (!text) return '';
        var s = String(text);
        s = s.replace(/(^|[^0-9])[0-9]{14}(?![0-9])/g, '$1 ');
        s = s.replace(/[\/\\_:]/g, ' ');
        s = s.replace(/(^|\s)[0-9]+(?=\s|$)/g, ' ');
        return s.replace(/\s+/g, ' ').trim();
    }

    function findRoleCell(row, className, configuredName, aliases) {
        if (!row) return null;
        var tds = row.getElementsByTagName('td');
        var normConfigured = (configuredName && String(configuredName).trim()) ? String(configuredName).trim().toLowerCase() : '';
        if (normConfigured) {
            for (var c = 0; c < tds.length; c++) {
                var tdc = tds[c];
                if (tdc.classList && tdc.classList.contains('kw-tag-control')) continue;
                var colC = tdc.getAttribute('data-col');
                if (colC && String(colC).trim().toLowerCase() === normConfigured) return tdc;
            }
        }
        var names = [];
        for (var a = 0; a < aliases.length; a++) {
            var norm = String(aliases[a]).trim().toLowerCase();
            if (norm && names.indexOf(norm) === -1) names.push(norm);
        }
        for (var i = 0; i < tds.length; i++) {
            var td = tds[i];
            if (td.classList && td.classList.contains('kw-tag-control')) continue;
            var col = td.getAttribute('data-col');
            if (col && names.indexOf(String(col).trim().toLowerCase()) !== -1) return td;
        }
        for (var j = 0; j < tds.length; j++) {
            var td2 = tds[j];
            if (td2.classList && td2.classList.contains('kw-tag-control')) continue;
            if (className && td2.classList && td2.classList.contains(className)) return td2;
        }
        return null;
    }

    function resolveRowTranslationText(row) {
        var cols = resolveRoleColumns(null);
        var cell = findRoleCell(row, 'col-translation', cols.word_translation, ['WordDestination', 'word_translation']);
        if (isPendingCell(cell)) return '';
        var raw = (cell.textContent || cell.innerText || '').trim();
        return isUnfinishedTranslation(cell, raw) ? '' : sanitizeSpokenText(raw);
    }

    function resolveRowSourceText(row, mode) {
        var cols = resolveRoleColumns(null);
        var lemmaCell = findRoleCell(row, 'col-lemma', cols.lemma, ['WordSource', 'lemma']);
        var infCell = findRoleCell(row, 'col-inflected', cols.inflected, ['WordSourceInflectedForm', 'inflected']);
        var lemma = lemmaCell ? (lemmaCell.textContent || lemmaCell.innerText || '').trim() : '';
        var inflected = infCell ? (infCell.textContent || infCell.innerText || '').trim() : '';
        var raw = (mode === 'inflection' && inflected) ? inflected : (lemma || inflected);
        return sanitizeSpokenText(raw);
    }

    function readDomText(id) {
        var el = document.getElementById(id);
        return el ? (el.textContent || el.innerText || '').trim() : '';
    }

    function resolveSourceLang(w) {
        if (typeof w.getSessionLang === 'function') return w.getSessionLang();
        var s = w.AppState || {};
        var b = s.bootstrap || {};
        return s.language || b.language || b.lang || readDomText('session-lang');
    }

    function resolveStateTargetLang(s) {
        var direct = s.target_lang || s.target_language;
        if (direct) return direct;
        var b = s.bootstrap || {};
        return b.target_language || b.target_lang || '';
    }

    function resolveTargetLang(w) {
        if (typeof w.getSessionTargetLang === 'function') return w.getSessionTargetLang();
        return resolveStateTargetLang(w.AppState || {}) || readDomText('session-target-lang');
    }

    function resolveRmbAudio(w, row, mode) {
        if (mode === 'word_translation') {
            return { text: resolveRowTranslationText(row), lang: resolveTargetLang(w) };
        }
        return { text: resolveRowSourceText(row, mode), lang: resolveSourceLang(w) };
    }

    function legacyMatrixWords(state) {
        if (!state || !Array.isArray(state.data_rows)) return null;
        var headers = state.headers || [];
        var cols = resolveRoleColumns(state);
        var lemmaIdx = findHeaderIndex(headers, cols.lemma, ['WordSource', 'lemma']);
        var transIdx = findHeaderIndex(headers, cols.word_translation, ['WordDestination', 'word_translation']);
        if (lemmaIdx < 0 || transIdx < 0) {
            throw new Error('Legacy table rows require ' + cols.lemma + ' and ' + cols.word_translation + ' headers');
        }
        return state.data_rows.map(function(row, index) { return legacyMatrixWord(headers, row, index, cols); });
    }

    function legacyMatrixWord(headers, row, index, cols) {
        var resolvedCols = cols || resolveRoleColumns(null);
        var roleMap = [
            ['inflected', resolvedCols.inflected, ['WordSourceInflectedForm', 'inflected']],
            ['lemma', resolvedCols.lemma, ['WordSource', 'lemma']],
            ['translation', resolvedCols.word_translation, ['WordDestination', 'word_translation']],
            ['ipa', resolvedCols.ipa, ['WordSourceIPA', 'ipa']],
            ['morphology', resolvedCols.morphology, ['WordSourceMorphologyAI', 'morphology']],
            ['pos', resolvedCols.pos, ['WordSourcePOS', 'pos']],
            ['gender', resolvedCols.gender, ['WordSourceGender', 'gender']]
        ];
        var word = {row_id: index, token_order: index, sentence_idx: 1};
        roleMap.forEach(function(spec) {
            var idx = findHeaderIndex(headers, spec[1], spec[2]);
            if (idx >= 0) word[spec[0]] = row[idx] || '';
        });
        var tokIdx = findHeaderIndex(headers, resolvedCols.token_order, ['TokenOrder', 'token_order']);
        if (tokIdx >= 0 && row[tokIdx] !== undefined && String(row[tokIdx]).trim() !== '') {
            word.token_order = Number(row[tokIdx]);
        }
        var sentIdx = findHeaderIndex(headers, resolvedCols.sentence_index, ['SentenceSourceIndex', 'sentence_index']);
        if (sentIdx >= 0 && row[sentIdx] !== undefined && String(row[sentIdx]).trim() !== '') {
            word.sentence_idx = Number(row[sentIdx]);
        }
        if (isStoredTranslationFailure(word.translation)) word.translation = '';
        return word;
    }

    function legacySelectionIds(state) {
        return (state && (state.selectedRowIds || state.selected_ids)) || undefined;
    }

    function legacySelectionRowMap(state, selectedIds) {
        var map = {};
        if (state && state.selectedRowIdsMap && typeof state.selectedRowIdsMap === 'object') {
            Object.keys(state.selectedRowIdsMap).forEach(function(id) {
                if (state.selectedRowIdsMap[id]) map[String(id)] = true;
            });
        }
        if (Array.isArray(selectedIds)) {
            selectedIds.forEach(function(id) { map[String(id)] = true; });
        }
        return map;
    }

    /**
     * LemmaTable component projection
     */
    var LemmaTable = {

        table: null,

        tbody: null,

        _mounted: false,

        _contextHandler: null,

        /**
         * Mount component to DOM container
         * @param {HTMLTableElement|string} target
         */
        mount: function (target) {
            var next = typeof target === 'string' ? document.querySelector(target) : target;
            if (this._mounted && this.table === next) return;
            this.dispose();
            if (typeof target === 'string') {
                this.table = (document.querySelector(target));
            } else {
                this.table = target;
            }
            if (this.table) {
                this._mounted = true;
                this.tbody = this.table.querySelector('tbody');
                this.bindEvents();
            }
        },

        dispose: function () {
            if (this.table && this._contextHandler) this.table.removeEventListener('contextmenu', this._contextHandler);
            this._contextHandler = null;
            this._mounted = false;
        },

        /**
         * Render table rows from session state or card vocabulary items
         * @param {SessionState} state
         * @param {Array<VocabularyRow>} [words]
         */
        render: function (state, words) {
            if (!this.table) return;
            this.tbody = this.table.querySelector('tbody');
            if (!this.tbody) return;
            var rows = words || legacyMatrixWords(state);
            if (!rows) return;
            var selectedIds = legacySelectionIds(state);
            window.WorkspaceTabs.bindCardWordsToTbody(this.tbody, rows, legacySelectionRowMap(state, selectedIds), selectedIds);
        },

        /**
         * Backward-compatibility alias for render
         * @param {SessionState} state
         * @param {Array<VocabularyRow>} [words]
         */
        renderRows: function (state, words) {
            return this.render(state, words);
        },

        /**
         * Bind table row click, hover, and contextmenu audio events
         */
        bindEvents: function () {
            if (!this.table) return;

            this._contextHandler = /** @param {Event} e */ function (e) {
                var target = (e.target);
                var row = target && target.closest ? target.closest('#lemma-table tbody tr') : null;
                if (row) {
                    var w = (window);
                    if (w.__deskHandleMouseUp) {
                        e.preventDefault();
                        return;
                    }
                    var rmbCfg = resolveRmbConfig(w);
                    if (rmbCfg.enabled) {
                        e.preventDefault();
                        var audio = resolveRmbAudio(w, row, rmbCfg.source);
                        if (audio.text && audio.lang && typeof w.playAudio === 'function') {
                            w.playAudio(audio.text, audio.lang);
                        }
                    }
                }
            };
            this.table.addEventListener('contextmenu', this._contextHandler);
        }
    };

    // Expose on global window object
    var w = (typeof window !== 'undefined' ? window : null);
    if (w) {
        w.LemmaTable = LemmaTable;
    }

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = LemmaTable;
    }
})();
