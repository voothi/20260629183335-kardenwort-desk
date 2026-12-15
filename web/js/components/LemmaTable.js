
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

    function requireTranslationValidator(fnName) {
        if (typeof window !== 'undefined' && typeof window[fnName] === 'function') {
            return window[fnName];
        }
        throw new Error('LemmaTable requires canonical ' + fnName + ' from web/js/translation-validation.js');
    }

    function isStoredTranslationFailure(value) {
        return requireTranslationValidator('isStoredTranslationFailure')(value);
    }

    function isUnfinishedTranslation(cell, raw) {
        return requireTranslationValidator('isUnfinishedTranslationText')(cell, raw);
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
        if (typeof window !== 'undefined' && typeof window.findSemanticCell === 'function') {
            return window.findSemanticCell(row, className, configuredName, aliases);
        }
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

    var _SKELETON_PROVIDER_LABELS = {
        argos: 'Argos...',
        google: 'Google...',
        deepl: 'DeepL...',
        intellifiller: 'IntelliFiller...'
    };

    var _PROVENANCE_LABELS = {
        argos: 'Translated via Argos (offline)',
        google: 'Translated via Google',
        deepl: 'Translated via DeepL',
        lingva: 'Translated via Lingva',
        intellifiller: 'Translated via IntelliFiller (AI)',
        ai: 'Translated via IntelliFiller (AI)',
        'corpus:wordfill': 'Pre-filled from Corpus (WordFill)',
        'wordfill:corpus': 'Pre-filled from Corpus (WordFill)',
        'cached:sqlite': 'Loaded from session cache (SQLite)',
        'cached:file': 'Loaded from translation file cache'
    };

    var _GENDER_CODE_MAP = {
        m: 'm',
        masc: 'm',
        masculine: 'm',
        der: 'm',
        f: 'f',
        fem: 'f',
        feminine: 'f',
        die: 'f',
        n: 'n',
        neut: 'n',
        neuter: 'n',
        das: 'n'
    };

    var _GERMAN_ARTICLE_BY_CODE = { m: 'der', f: 'die', n: 'das' };
    var _UNICODE_BOLD_RANGES = [[65, 90, 0x1D5D4], [97, 122, 0x1D5EE], [48, 57, 0x1D7EC]];

    function formatProviderSkeletonLabel(providerName) {
        if (!providerName) return 'Loading...';
        var name = String(providerName).trim().toLowerCase();
        if (_SKELETON_PROVIDER_LABELS[name]) return _SKELETON_PROVIDER_LABELS[name];
        return name.charAt(0).toUpperCase() + name.slice(1) + '...';
    }

    function stripProvenancePrefix(original) {
        if (original.indexOf('live:') === 0) return { value: original.substring(5), prefixed: true };
        if (original.indexOf('provider:') === 0) return { value: original.substring(9), prefixed: true };
        return { value: original, prefixed: false };
    }

    function formatProvenanceTooltip(prov) {
        if (!prov) return '';
        var original = String(prov).trim();
        var stripped = stripProvenancePrefix(original);
        var pLower = stripped.value.toLowerCase();
        if (_PROVENANCE_LABELS[pLower]) return _PROVENANCE_LABELS[pLower];
        if (pLower.indexOf('corpus:wordfill:') === 0) {
            return 'Pre-filled from Corpus (ZID: ' + original.substring(16) + ')';
        }
        if (pLower.indexOf('fallback:') === 0) {
            return 'Translated via fallback (' + original.substring(9) + ')';
        }
        if (stripped.prefixed) {
            return 'Translated via ' + stripped.value.charAt(0).toUpperCase() + stripped.value.slice(1);
        }
        return original;
    }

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

    function toUnicodeBoldChar(code, ch) {
        for (var r = 0; r < _UNICODE_BOLD_RANGES.length; r++) {
            var spec = _UNICODE_BOLD_RANGES[r];
            if (code >= spec[0] && code <= spec[1]) {
                return String.fromCodePoint(spec[2] + (code - spec[0]));
            }
        }
        return ch;
    }

    function toUnicodeBold(text) {
        if (!text) return '';
        var res = '';
        for (var i = 0; i < text.length; i++) {
            res += toUnicodeBoldChar(text.charCodeAt(i), text[i]);
        }
        return res;
    }

    function parseTargetTokenIndices(tokenOrder) {
        var targetIndices = {};
        if (tokenOrder === undefined || tokenOrder === null) return targetIndices;
        var tStr = String(tokenOrder).trim();
        if (tStr.indexOf('+') === -1) return targetIndices;
        var parts = tStr.split('+');
        for (var i = 0; i < parts.length; i++) {
            var num = parseInt(String(parts[i].trim()), 10);
            if (!isNaN(num)) targetIndices[num] = true;
        }
        return targetIndices;
    }

    function extractComponentWords(comp) {
        var lower = comp.toLowerCase();
        var compWords = lower.match(/[\p{L}\p{N}]+/gu) || lower.match(/[a-zA-Z0-9äöüÄÖÜßа-яА-ЯёЁ]+/g) || [];
        var filtered = [];
        for (var j = 0; j < compWords.length; j++) {
            if (compWords[j] && !/^\d{14}$/.test(compWords[j])) {
                filtered.push(compWords[j]);
            }
        }
        return filtered;
    }

    function addWordsToMap(words, targetWords) {
        for (var i = 0; i < words.length; i++) {
            targetWords[words[i]] = true;
        }
    }

    function isStemMatch(fw, lemmaClean) {
        return fw.length >= 3 && (fw.indexOf(lemmaClean) === 0 || lemmaClean.indexOf(fw) === 0);
    }

    function collectSlugMatches(compFiltered, lemmaClean) {
        var exact = [];
        for (var m = 0; m < compFiltered.length; m++) {
            if (compFiltered[m] === lemmaClean) exact.push(compFiltered[m]);
        }
        if (exact.length > 0) return exact;
        var stems = [];
        for (var s = 0; s < compFiltered.length; s++) {
            if (isStemMatch(compFiltered[s], lemmaClean)) stems.push(compFiltered[s]);
        }
        return stems.length > 0 ? stems : compFiltered;
    }

    function isSlugComponent(comp) {
        return comp.indexOf('+') === -1 && (comp.indexOf('-') !== -1 || comp.indexOf('_') !== -1 || /\b\d{14}\b/.test(comp));
    }

    function collectComponentTargetWords(comp, lemmaClean, targetWords) {
        if (!comp) return;
        var compFiltered = extractComponentWords(comp);
        if (isSlugComponent(comp) && lemmaClean) {
            addWordsToMap(collectSlugMatches(compFiltered, lemmaClean), targetWords);
            return;
        }
        addWordsToMap(compFiltered, targetWords);
    }

    function collectInflectedTargetWords(inflectedVal, lemma) {
        var targetWords = {};
        var lemmaClean = (lemma && String(lemma).trim()) ? String(lemma).trim().toLowerCase() : null;
        var rawComponents = String(inflectedVal || '').split(',');
        for (var c = 0; c < rawComponents.length; c++) {
            collectComponentTargetWords(rawComponents[c].trim(), lemmaClean, targetWords);
        }
        if (lemmaClean) targetWords[lemmaClean] = true;
        return targetWords;
    }

    function splitSentenceTokens(sentenceText) {
        var tokens = [];
        try {
            tokens = sentenceText.split(/([\p{L}\p{N}]+)/u);
        } catch (e) {
            tokens = sentenceText.split(/([a-zA-Z0-9äöüÄÖÜßа-яА-ЯёЁ]+)/);
        }
        if (tokens.length === 1 && sentenceText.indexOf(' ') !== -1) {
            tokens = sentenceText.split(/([a-zA-Z0-9äöüÄÖÜßа-яА-ЯёЁ]+)/);
        }
        return tokens;
    }

    function isWordToken(tok) {
        try {
            return /[\p{L}\p{N}]/u.test(tok);
        } catch (e) {
            return /[a-zA-Z0-9äöüÄÖÜßа-яА-ЯёЁ]/.test(tok);
        }
    }

    function shouldBoldToken(tok, wordIdx, hasIndices, targetIndices, targetWords) {
        if (hasIndices && Object.prototype.hasOwnProperty.call(targetIndices, wordIdx)) {
            return true;
        }
        return Object.prototype.hasOwnProperty.call(targetWords, tok.toLowerCase());
    }

    function boldSentenceTokens(sentenceText, targetIndices, targetWords) {
        var tokens = splitSentenceTokens(sentenceText);
        var wordIdx = 0;
        var hasIndices = Object.keys(targetIndices).length > 0;
        for (var k = 0; k < tokens.length; k++) {
            if (!isWordToken(tokens[k])) continue;
            if (shouldBoldToken(tokens[k], wordIdx, hasIndices, targetIndices, targetWords)) {
                tokens[k] = toUnicodeBold(tokens[k]);
            }
            wordIdx++;
        }
        return tokens.join('').trim();
    }

    function formatInflectedTooltip(sentenceText, inflectedVal, tokenOrder, lemma) {
        if (!sentenceText) return (inflectedVal || '').trim();
        if (!inflectedVal) return sentenceText.trim();
        var targetIndices = parseTargetTokenIndices(tokenOrder);
        var targetWords = collectInflectedTargetWords(inflectedVal, lemma);
        var boldSentence = boldSentenceTokens(sentenceText, targetIndices, targetWords);
        var boldHeader = toUnicodeBold(String(inflectedVal).trim());
        if (boldHeader && boldSentence) return boldHeader + '\n' + boldSentence;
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

    function grammarArray(grammar, key) {
        return (grammar && Array.isArray(grammar[key])) ? grammar[key] : [];
    }

    function normalizeGenderCode(genderVal) {
        if (!genderVal) return '';
        var clean = String(genderVal).trim().replace(/\.+$/, '').toLowerCase();
        return _GENDER_CODE_MAP[clean] || '';
    }

    function hasLeadingGermanArticle(lowerLemma, grammar) {
        var articles = grammarArray(grammar, 'german_articles');
        for (var i = 0; i < articles.length; i++) {
            var art = articles[i];
            if (lowerLemma === art || lowerLemma.indexOf(art + ' ') === 0) return true;
        }
        return false;
    }

    function trimPosPart(p) {
        return p.trim().replace(/\.+$/, '');
    }

    function isNonNounOnlyPos(pos, grammar) {
        var posParts = String(pos).toLowerCase().split(',').map(trimPosPart).filter(Boolean);
        var nounTags = grammarArray(grammar, 'noun_tags');
        var nonNounTags = grammarArray(grammar, 'non_noun_tags');
        var hasNoun = false;
        var hasNonNoun = false;
        for (var j = 0; j < posParts.length; j++) {
            if (nounTags.indexOf(posParts[j]) !== -1) hasNoun = true;
            if (nonNounTags.indexOf(posParts[j]) !== -1) hasNonNoun = true;
        }
        return hasNonNoun && !hasNoun;
    }

    function isGermanPronounOrLower(cleanLemma, lowerLemma, grammar) {
        if (/^[a-zäöüß]/.test(cleanLemma)) return true;
        return grammarArray(grammar, 'german_pronouns').indexOf(lowerLemma) !== -1;
    }

    function resolveTooltipLang(lang) {
        if (lang) return String(lang).toLowerCase();
        if (typeof window === 'undefined') return '';
        var live = typeof window.getSessionLang === 'function' ? window.getSessionLang() : '';
        if (live) return String(live).toLowerCase();
        var cfgLang = window.AppConfig ? window.AppConfig.language : '';
        return String(cfgLang || '').toLowerCase();
    }

    function formatGermanLemmaTooltip(cleanLemma, gender, pos) {
        var grammar = getGrammarConfig();
        var lowerLemma = cleanLemma.toLowerCase();
        if (hasLeadingGermanArticle(lowerLemma, grammar)) return cleanLemma;
        var skipArticle = pos
            ? isNonNounOnlyPos(pos, grammar)
            : isGermanPronounOrLower(cleanLemma, lowerLemma, grammar);
        if (skipArticle) return cleanLemma;
        var article = _GERMAN_ARTICLE_BY_CODE[normalizeGenderCode(gender)];
        return article ? article + ' ' + cleanLemma : cleanLemma;
    }

    function formatLemmaTooltip(lemma, gender, lang, pos) {
        if (!lemma) return '';
        var cleanLemma = String(lemma).trim();
        if (!cleanLemma || resolveTooltipLang(lang) !== 'de') return cleanLemma;
        return formatGermanLemmaTooltip(cleanLemma, gender, pos);
    }

    function lookupPosFullName(pClean, posMap) {
        if (!posMap) return pClean;
        var direct = posMap[pClean] || posMap[pClean.toUpperCase()] || posMap[pClean.toLowerCase()];
        if (direct) return direct;
        var stripped = pClean.replace(/\.+$/, '').toLowerCase();
        return posMap[stripped] || pClean;
    }

    function formatPosPart(p) {
        return formatPosTooltip(p.trim());
    }

    function formatPosTooltip(posVal) {
        if (!posVal) return '';
        var pClean = String(posVal).trim();
        if (!pClean) return '';
        if (pClean.indexOf(',') !== -1) {
            return pClean.split(',').map(formatPosPart).filter(Boolean).join(', ');
        }
        var grammar = getGrammarConfig();
        return lookupPosFullName(pClean, grammar ? grammar.pos_full_name_map : null);
    }

    function endsWithAny(word, suffixes) {
        for (var i = 0; i < suffixes.length; i++) {
            if (word.endsWith(suffixes[i])) return true;
        }
        return false;
    }

    function mascSuffixMinLen(suf) {
        if (suf === 'mann' || suf === 'or') return 4;
        if (suf === 'partner') return 7;
        return suf === 'ismus' ? 6 : 5;
    }

    function femSuffixMinLen(suf) {
        if (suf === 'ik' || suf === 'ei') return 4;
        return suf === 'schaft' ? 6 : 5;
    }

    function neutSuffixMinLen(suf) {
        return (suf === 'tum' || suf === 'um') ? 4 : 5;
    }

    function matchMascSuffix(word, grammar) {
        var list = grammarArray(grammar, 'suffixes_masculine');
        var excluded = grammarArray(grammar, 'suffix_excluded_ent');
        for (var i = 0; i < list.length; i++) {
            var suf = list[i];
            if (suf === 'ent' && endsWithAny(word, excluded)) continue;
            if (word.length >= mascSuffixMinLen(suf) && word.endsWith(suf)) return '-' + suf;
        }
        return null;
    }

    function matchesFemInSuffix(word, excluded) {
        return word.length > 4 && excluded.indexOf(word) === -1 && word.endsWith('in');
    }

    function matchFemSuffix(word, grammar) {
        var list = grammarArray(grammar, 'suffixes_feminine');
        var excluded = grammarArray(grammar, 'suffix_excluded_in');
        for (var j = 0; j < list.length; j++) {
            var suf = list[j];
            if (suf === 'in') {
                if (matchesFemInSuffix(word, excluded)) return '-in';
                continue;
            }
            if (word.length >= femSuffixMinLen(suf) && word.endsWith(suf)) return '-' + suf;
        }
        return null;
    }

    function matchNeutSuffix(word, grammar) {
        var list = grammarArray(grammar, 'suffixes_neuter');
        for (var k = 0; k < list.length; k++) {
            var suf = list[k];
            if (word.length >= neutSuffixMinLen(suf) && word.endsWith(suf)) return '-' + suf;
        }
        return null;
    }

    function detectGermanGenderSuffix(lemma, genderCode) {
        if (!lemma) return null;
        var word = String(lemma).trim().toLowerCase();
        var grammar = getGrammarConfig();
        if (!word || !grammar) return null;
        if (genderCode === 'm') return matchMascSuffix(word, grammar);
        if (genderCode === 'f') return matchFemSuffix(word, grammar);
        if (genderCode === 'n') return matchNeutSuffix(word, grammar);
        return null;
    }

    function isAiProvenance(provenance) {
        if (!provenance) return false;
        var pStr = String(provenance).trim().toLowerCase();
        return pStr.indexOf('intellifiller') !== -1 || pStr === 'ai' || pStr === 'live:ai';
    }

    function lookupGenderFullName(gClean) {
        var grammar = getGrammarConfig();
        if (!grammar || !grammar.gender_full_name_map || typeof grammar.gender_full_name_map !== 'object') {
            return '';
        }
        return grammar.gender_full_name_map[gClean] || '';
    }

    function formatGenderTooltip(genderVal, lemma, provenance) {
        if (!genderVal) return '';
        var gClean = String(genderVal).trim().replace(/\.+$/, '').toLowerCase();
        var genderName = lookupGenderFullName(gClean);
        if (!genderName) return '';
        var aiFlag = isAiProvenance(provenance);
        var suffix = detectGermanGenderSuffix(lemma, normalizeGenderCode(genderVal));
        if (aiFlag && suffix) return genderName + ' (AI: IntelliFiller · Suffix: ' + suffix + ')';
        if (suffix) return genderName + ' (Suffix: ' + suffix + ')';
        return aiFlag ? genderName + ' (AI: IntelliFiller)' : genderName;
    }

    function formatPrefixedClassification(valStr) {
        var parts = valStr.split(':');
        var prefix = parts[0].trim();
        var level = parts.slice(1).join(':').trim();
        return (prefix.charAt(0).toUpperCase() + prefix.slice(1)) + ': ' + level;
    }

    function formatRoleClassification(valStr, role) {
        var r = String(role).trim();
        if (r.toLowerCase().indexOf('classification') === 0) {
            r = r.substring(14).trim();
        }
        if (!r) return valStr;
        return (r.charAt(0).toUpperCase() + r.slice(1)) + ': ' + valStr;
    }

    function formatClassificationTooltip(classVal, role) {
        if (!classVal) return '';
        var valStr = String(classVal).trim();
        if (!valStr) return '';
        if (valStr.indexOf(':') !== -1) return formatPrefixedClassification(valStr);
        return role ? formatRoleClassification(valStr, role) : valStr;
    }

    function normalizeExistingGenderBadge(raw) {
        var match = raw.match(/\bkw-gender-(m|f|n)\b/i);
        if (!match) return '';
        var code = match[1].toLowerCase();
        return '<span class="kw-gender kw-gender-' + code + '">' + code + '</span>';
    }

    function formatGenderBadge(genderVal) {
        if (!genderVal) return '';
        var g = String(genderVal).trim();
        if (g.indexOf('<span') !== -1) return normalizeExistingGenderBadge(g);
        var code = normalizeGenderCode(g);
        return code ? '<span class="kw-gender kw-gender-' + code + '">' + code + '</span>' : '';
    }

    var LemmaFormatters = {
        formatProviderSkeletonLabel: formatProviderSkeletonLabel,
        formatProvenanceTooltip: formatProvenanceTooltip,
        formatTranslationCellTooltip: formatTranslationCellTooltip,
        toUnicodeBold: toUnicodeBold,
        formatInflectedTooltip: formatInflectedTooltip,
        readBootGrammarConfig: readBootGrammarConfig,
        getGrammarConfig: getGrammarConfig,
        formatLemmaTooltip: formatLemmaTooltip,
        formatPosTooltip: formatPosTooltip,
        detectGermanGenderSuffix: detectGermanGenderSuffix,
        isAiProvenance: isAiProvenance,
        formatGenderTooltip: formatGenderTooltip,
        formatClassificationTooltip: formatClassificationTooltip,
        formatGenderBadge: formatGenderBadge
    };

    // Expose on global window object
    var w = (typeof window !== 'undefined' ? window : null);
    if (w) {
        w.LemmaTable = LemmaTable;
        w.LemmaFormatters = LemmaFormatters;
        w.formatProviderSkeletonLabel = formatProviderSkeletonLabel;
        w.formatProvenanceTooltip = formatProvenanceTooltip;
        w.formatTranslationCellTooltip = formatTranslationCellTooltip;
        w.toUnicodeBold = toUnicodeBold;
        w.formatInflectedTooltip = formatInflectedTooltip;
        w.formatLemmaTooltip = formatLemmaTooltip;
        w.formatPosTooltip = formatPosTooltip;
        w.detectGermanGenderSuffix = detectGermanGenderSuffix;
        w.formatGenderTooltip = formatGenderTooltip;
        w.formatClassificationTooltip = formatClassificationTooltip;
        w.formatGenderBadge = formatGenderBadge;
    }

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = LemmaTable;
    }
})();
