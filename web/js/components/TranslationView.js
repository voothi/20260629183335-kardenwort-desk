
/**
 * @file TranslationView.js
 * Shared domain shapes are documented once in ../types.js.
 * Autonomous JavaScript client component for rendering sentence translation,
 * clean word spans, rainbow link connections with invariant padding: 0, and RMB context audio.
 */

(function () {
    var SAFE_PREBUILT_STREAM = /^(?:[^<>]*<span class="word"(?:\s+data-(?:order|sentence-idx)="\d+"){0,2}>[^<>]*<\/span>)+[^<>]*$/;

    function compatibilityTranslationHtml(text) {
        if (typeof window.escapeHtml !== 'function') throw new Error('Required canonical escapeHtml helper is unavailable');
        var raw = String(text || '');
        if (raw.indexOf('<span class="word"') !== -1 && SAFE_PREBUILT_STREAM.test(raw)) {
            return raw.replace(/<span class="word"((?:\s+data-(?:order|sentence-idx)="\d+"){0,2})>([^<>]*)<\/span>|([^<>]+)/g, function (match, attrs, inner, plain) {
                if (plain !== undefined) return window.escapeHtml(plain);
                return '<span class="word"' + (attrs || '') + '>' + window.escapeHtml(inner) + '</span>';
            });
        }
        return window.escapeHtml(raw);
    }

    function translationContext(container) {
        return container.getAttribute('data-sentence-idx') || '0';
    }

    function translationIsPending(container) {
        return container.querySelector('[data-pending="true"]') || container.querySelector('.skeleton-loader') || container.classList.contains('skeleton-loader');
    }

    /**
     * TranslationView component projection
     */
    var TranslationView = {

        container: null,

        _mounted: false,

        _contextHandler: null,

        _projectionContext: null,

        _projectionHtml: null,

        /**
         * Mount component to DOM container
         * @param {HTMLElement|string} target
         */
        mount: function (target) {
            var next = typeof target === 'string' ? document.querySelector(target) : target;
            if (this._mounted && this.container === next) return;
            this.dispose();
            if (typeof target === 'string') {
                this.container = (document.querySelector(target));
            } else {
                this.container = target;
            }
            if (this.container) {
                this._mounted = true;
                this.bindEvents();
            }
        },

        dispose: function () {
            if (this.container && this._contextHandler) this.container.removeEventListener('contextmenu', this._contextHandler);
            this._contextHandler = null;
            this._mounted = false;
            this._projectionContext = null;
            this._projectionHtml = null;
        },

        /** Project canonical translation HTML; callers supply the active sentence context. */
        project: function (html, context) {
            var container = this.container;
            if (!container) return false;
            var probe = document.createElement('div');
            probe.innerHTML = html;
            var pending = translationIsPending(container);
            var probePending = translationIsPending(probe);
            if (pending && probePending) {
                var existingSkel = container.querySelector('.skeleton-loader, [data-pending="true"]') || container;
                var nextLabel = (probe.textContent || '').trim();
                if (nextLabel && existingSkel.textContent !== nextLabel) {
                    existingSkel.textContent = nextLabel;
                    existingSkel.setAttribute('title', nextLabel);
                }
                this._projectionContext = context;
                this._projectionHtml = html;
                return false;
            }
            if (!pending && this._projectionContext === context && this._projectionHtml === html && container.textContent === probe.textContent) return false;
            container.classList.remove('skeleton-loader');
            container.removeAttribute('data-pending');
            container.innerHTML = html;
            this._projectionContext = context;
            this._projectionHtml = html;
            window.tokenizeTranslation();
            return true;
        },

        /**
         * Render translation text into token spans
         * @param {SessionState} state
         */
        render: function (state) {
            if (!this.container) return;
            var text = state.translated_text || state.sentence_translation || '';
            if (!text) return;
            var changed = this.project(compatibilityTranslationHtml(text), translationContext(this.container));
            window.applyTextProvenance(this.container);
            return changed;
        },

        /**
         * Bind mouse events for contextmenu audio
         */
        bindEvents: function () {
            if (!this.container) return;
            this._contextHandler = /** @param {Event} e */ function (e) {
                var target = (e.target);
                var span = target && target.closest ? target.closest('#translation-container span.word') : null;
                if (span) {
                    var w = (window);
                    if (w.__selectableTextMode || w.__deskJustFinishedDrag) {
                        return;
                    }
                    if (typeof w.resolveAudioRmbConfig !== 'function') {
                        throw new Error('TranslationView requires canonical resolveAudioRmbConfig from web/js/translation-validation.js');
                    }
                    if (w.resolveAudioRmbConfig(w).enabled) {
                        e.preventDefault();
                        var text = span.getAttribute('data-word') || span.textContent || '';
                        var lang = (typeof w.getSessionTargetLang === 'function') ? w.getSessionTargetLang() : (w.AppState && (w.AppState.target_lang || w.AppState.target_language || (w.AppState.bootstrap && (w.AppState.bootstrap.target_language || w.AppState.bootstrap.target_lang)))) || '';
                        if (typeof w.playAudio === 'function') {
                            w.playAudio(text, lang);
                        }
                    }
                }
            };
            this.container.addEventListener('contextmenu', this._contextHandler);
        }
    };

    function readDomProvider(id) {
        if (typeof document === 'undefined' || !document.getElementById) return '';
        var el = document.getElementById(id);
        return el ? (el.textContent || el.innerText || '').trim() : '';
    }

    function getTextBaseProvider() {
        var domVal = readDomProvider('text-base-provider');
        if (domVal) return domVal;
        var st = (typeof window !== 'undefined' && window.AppState) ? window.AppState : null;
        return (st && (st.activeTextProvider || st.active_text_provider)) || 'google';
    }

    function getLemmaBaseProvider() {
        var domVal = readDomProvider('lemma-base-provider');
        if (domVal) return domVal;
        var st = (typeof window !== 'undefined' && window.AppState) ? window.AppState : null;
        return (st && (st.activeLemmaProvider || st.active_lemma_provider)) || 'google';
    }

    function normalizeProviderName(newProvider) {
        if (!newProvider) return '';
        var provStr = String(newProvider).trim();
        if (provStr.indexOf('live:') === 0) {
            provStr = provStr.substring(5).trim();
        }
        var lower = provStr.toLowerCase();
        return (!lower || lower === 'default') ? '' : lower;
    }

    function capitalizeProviderName(pLower) {
        if (pLower === 'deepl') return 'DeepL';
        if (pLower === 'intellifiller') return 'IntelliFiller';
        return pLower.charAt(0).toUpperCase() + pLower.slice(1);
    }

    var _TEXT_TASK_TYPES = { text: true, sentence: true, all: true };
    var _LEMMA_TASK_TYPES = { lemma: true, word: true, all: true };

    function parseProviderTaskFlags(taskType) {
        var tType = taskType ? String(taskType).trim().toLowerCase() : '';
        if (!tType) return { isText: true, isLemma: true };
        return { isText: Boolean(_TEXT_TASK_TYPES[tType]), isLemma: Boolean(_LEMMA_TASK_TYPES[tType]) };
    }

    function syncProviderState(pLower, flags) {
        if (!window.AppState) {
            window.AppState = { rows: {}, selectedOccurrences: {}, overviewSelections: {}, activeTokenSelections: [] };
        }
        if (flags.isText) {
            var textEl = document.getElementById('text-base-provider');
            if (textEl) textEl.textContent = pLower;
            window.AppState.activeTextProvider = pLower;
            window.AppState.active_text_provider = pLower;
        }
        if (flags.isLemma) {
            var lemmaEl = document.getElementById('lemma-base-provider');
            if (lemmaEl) lemmaEl.textContent = pLower;
            window.AppState.activeLemmaProvider = pLower;
            window.AppState.active_lemma_provider = pLower;
        }
        window.AppState.activeProvider = pLower;
        window.AppState.active_provider = pLower;
    }

    var TITLE_ATTR_RE = /(^|\s)title=(?:"[^"]*"|'[^']*')/i;
    var TOOLTIP_ATTR_RE = /(^|\s)data-tooltip=(?:"[^"]*"|'[^']*')/i;

    function rewriteTagAttr(openTag, attrRe, attrName, safeVal) {
        if (attrRe.test(openTag)) {
            return openTag.replace(attrRe, function (_m, ws) {
                return ws + attrName + '="' + safeVal + '"';
            });
        }
        return openTag.replace(/^<(span|div)\b/i, function (m) {
            return m + ' ' + attrName + '="' + safeVal + '"';
        });
    }

    function rewriteSkeletonSpanTag(openTag, safeLabel, safeCapProv) {
        var nextTag = rewriteTagAttr(openTag, TITLE_ATTR_RE, 'title', safeLabel);
        return rewriteTagAttr(nextTag, TOOLTIP_ATTR_RE, 'data-tooltip', safeCapProv);
    }

    function rewriteSkeletonMarkup(html, label, capProv) {
        if (!html || html.indexOf('skeleton-loader') === -1) return html;
        if (typeof window.escapeHtml !== 'function') {
            throw new Error('Required canonical escapeHtml helper is unavailable');
        }
        var safeLabel = window.escapeHtml(label);
        var safeCapProv = window.escapeHtml(capProv);
        return html.replace(
            /(<(span|div)\b[^>]*class="[^"]*skeleton-loader[^"]*"[^>]*>)([^]*?)(<[/]\2>)/gi,
            function (match, openTag, tagName, innerText, closeTag) {
                return rewriteSkeletonSpanTag(openTag, safeLabel, safeCapProv) + safeLabel + closeTag;
            }
        );
    }

    function applySkeletonLabelToNode(node, label, capProv) {
        if (node.textContent !== label) node.textContent = label;
        if (node.getAttribute('title') !== String(label)) node.setAttribute('title', String(label));
        if (node.getAttribute('data-tooltip') !== String(capProv)) node.setAttribute('data-tooltip', String(capProv));
    }

    function syncTextContainerSkeletons(label, capProv) {
        var tc = document.getElementById('translation-container');
        if (!tc || !translationIsPending(tc)) return;
        var childSkels = tc.querySelectorAll('.skeleton-loader, [data-pending="true"]');
        if (childSkels.length > 0) {
            for (var i = 0; i < childSkels.length; i++) {
                applySkeletonLabelToNode(childSkels[i], label, capProv);
            }
            return;
        }
        if (tc.classList.contains('skeleton-loader') || tc.getAttribute('data-pending') === 'true') {
            applySkeletonLabelToNode(tc, label, capProv);
        }
    }

    function getWorkspaceCards() {
        if (!window.WorkspaceTabs || typeof window.WorkspaceTabs.getCards !== 'function') return [];
        return window.WorkspaceTabs.getCards() || [];
    }

    function syncCardTextSkeletons(label, capProv) {
        var cards = getWorkspaceCards();
        for (var c = 0; c < cards.length; c++) {
            var trans = cards[c].translated_text;
            if (!trans || String(trans).indexOf('skeleton-loader') === -1) continue;
            var nextCardTrans = rewriteSkeletonMarkup(trans, label, capProv);
            if (nextCardTrans !== trans) cards[c].translated_text = nextCardTrans;
        }
    }

    function syncLemmaTableSkeletons(label, capProv) {
        var selector = 'td.col-translation .skeleton-loader, td.col-translation[data-pending="true"] .skeleton-loader, td[data-col="WordDestination"] .skeleton-loader, td[data-col="word_translation"] .skeleton-loader';
        var tableSkels = document.querySelectorAll(selector);
        for (var k = 0; k < tableSkels.length; k++) {
            applySkeletonLabelToNode(tableSkels[k], label, capProv);
        }
    }

    function syncCardWordSkeleton(wordObj, pLower, label, capProv) {
        if (wordObj.is_pending) {
            if (wordObj.pending_provider !== pLower) {
                wordObj.pending_provider = pLower;
                wordObj.row_html = null;
            }
            return;
        }
        if (!wordObj.translation || wordObj.translation.indexOf('skeleton-loader') === -1) return;
        var nextWordTrans = rewriteSkeletonMarkup(wordObj.translation, label, capProv);
        if (nextWordTrans !== wordObj.translation) {
            wordObj.translation = nextWordTrans;
            wordObj.row_html = null;
        }
    }

    function syncCardWordSkeletons(pLower, label, capProv) {
        var cards = getWorkspaceCards();
        for (var wc = 0; wc < cards.length; wc++) {
            var words = cards[wc].words || [];
            for (var wi = 0; wi < words.length; wi++) {
                syncCardWordSkeleton(words[wi], pLower, label, capProv);
            }
        }
    }

    function updateActiveProvider(taskType, newProvider) {
        var pLower = normalizeProviderName(newProvider);
        if (!pLower) return;
        if (typeof window.formatProviderSkeletonLabel !== 'function') {
            throw new Error('Required canonical formatProviderSkeletonLabel helper is unavailable');
        }
        var label = window.formatProviderSkeletonLabel(pLower);
        var capProv = capitalizeProviderName(pLower);
        var flags = parseProviderTaskFlags(taskType);
        syncProviderState(pLower, flags);
        if (flags.isText) {
            syncTextContainerSkeletons(label, capProv);
            syncCardTextSkeletons(label, capProv);
        }
        if (flags.isLemma) {
            syncLemmaTableSkeletons(label, capProv);
            syncCardWordSkeletons(pLower, label, capProv);
        }
    }

    var TranslationProviderSync = {
        getTextBaseProvider: getTextBaseProvider,
        getLemmaBaseProvider: getLemmaBaseProvider,
        rewriteSkeletonMarkup: rewriteSkeletonMarkup,
        updateActiveProvider: updateActiveProvider
    };

    // Expose on global window object
    var w = (typeof window !== 'undefined' ? window : null);
    if (w) {
        w.TranslationView = TranslationView;
        w.TranslationProviderSync = TranslationProviderSync;
        w.getTextBaseProvider = getTextBaseProvider;
        w.getLemmaBaseProvider = getLemmaBaseProvider;
        w.updateActiveProvider = updateActiveProvider;
    }

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = TranslationView;
    }
})();
