
/**
 * @file WorkspaceTabs.js
 * Autonomous JavaScript client workspace tab controller managing sentence switching,
 * tab strip navigation, dynamic vocabulary row binding, and sentence isolation.
 * Shared domain shapes are documented once in ../types.js.
 */

(function () {
    'use strict';

    var WorkspaceTabs = (function () {

        var cards = [];

        var activeTabSeq = null;

        var activeSentenceIdx = 0;

        var masterSourceHtml = "";

        var selectedRowIdsMap = {};

        /**
         * @param {string|null|undefined} str
         * @returns {string}
         */
        function escapeHtml(str) {
            var w = (window);
            if (typeof w.escapeHtml === 'function') {
                return w.escapeHtml(str);
            }
            throw new Error('Required canonical escapeHtml helper is unavailable');
        }

        /** @param {unknown} value @returns {boolean} */
        function isStoredTranslationFailure(value) {
            var w = (window);
            if (typeof w.isStoredTranslationFailure === 'function') {
                return w.isStoredTranslationFailure(value);
            }
            throw new Error('Required canonical isStoredTranslationFailure helper is unavailable');
        }

        /** @param {unknown} value @returns {boolean} */
        function isUnfinishedTranslationValue(value) {
            var w = (window);
            if (typeof w.isUnfinishedTranslationValue === 'function') {
                return w.isUnfinishedTranslationValue(value);
            }
            throw new Error('Required canonical isUnfinishedTranslationValue helper is unavailable');
        }

        /**
         * @param {HTMLElement|Element|Window|Document|null} el
         * @param {string} type
         * @param {EventListenerOrEventListenerObject|Function} fn
         */
        function addEvent(el, type, fn) {
            var w = (window);
            if (typeof w.addEvent !== 'function') throw new Error('Required canonical addEvent helper is unavailable');
            return w.addEvent(el, type, fn);
        }

        /**
         * @param {Element|null} el
         * @param {string} cls
         */
        function addClass(el, cls) {
            var w = (window);
            if (typeof w.addClass !== 'function') throw new Error('Required canonical addClass helper is unavailable');
            return w.addClass(el, cls);
        }

        /**
         * @param {Element|null} el
         * @param {string} cls
         */
        function removeClass(el, cls) {
            var w = (window);
            if (typeof w.removeClass !== 'function') throw new Error('Required canonical removeClass helper is unavailable');
            return w.removeClass(el, cls);
        }

        /**
         * @returns {string}
         */

        function namedSessionValue(record, names) {
            if (!record) return '';
            for (var i = 0; i < names.length; i++) {
                if (record[names[i]]) return String(record[names[i]]);
            }
            return '';
        }

        function bootstrapSessionValue(record, names) {
            return namedSessionValue(record, names) || namedSessionValue(record && record.session_data, names);
        }

        function scriptSessionValue(names) {
            var script = document.getElementById('kardenwort-bootstrap');
            if (!script) return '';
            try {
                return bootstrapSessionValue(JSON.parse(script.textContent || '{}'), names);
            } catch (error) {
                console.error('[Kardenwort] Malformed workspace bootstrap:', error);
                throw error;
            }
        }

        function hostSessionValue(names, elementId) {
            var element = document.getElementById(elementId);
            var value = element ? (element.textContent || element.innerText || '').trim() : '';
            return value || namedSessionValue(window.AppState, names) || namedSessionValue(window.__CONFIG__, names);
        }

        function workspaceSessionValue(names, elementId) {
            var bootstrap = window.AppState && window.AppState.bootstrap;
            return bootstrapSessionValue(bootstrap, names) || hostSessionValue(names, elementId) || scriptSessionValue(names);
        }

        function getTextMode() {
            var mode = workspaceSessionValue(['text_mode'], 'text-mode');
            if (!mode) console.error('[Kardenwort] Missing workspace text mode in bootstrap or host metadata');
            return mode;
        }

        /**
         * @returns {string}
         */
        function getTextBaseProvider() {
            var w = (window);
            if (typeof w.getTextBaseProvider === 'function') return w.getTextBaseProvider();
            var el = document.getElementById('text-base-provider');
            if (el) return (el.textContent || el.innerText || '').trim();
            if (w.AppState && w.AppState.bootstrap) {
                if (w.AppState.bootstrap.text_base_provider || w.AppState.bootstrap.provider) {
                    return w.AppState.bootstrap.text_base_provider || w.AppState.bootstrap.provider;
                }
                if (w.AppState.bootstrap.ui_config && w.AppState.bootstrap.ui_config.text_base_provider) {
                    return w.AppState.bootstrap.ui_config.text_base_provider;
                }
            }
            if (w.__CONFIG__ && (w.__CONFIG__.text_base_provider || w.__CONFIG__.provider)) {
                return w.__CONFIG__.text_base_provider || w.__CONFIG__.provider;
            }
            var bootEl = document.getElementById('kardenwort-bootstrap');
            if (bootEl) {
                try {
                    var parsed = JSON.parse(bootEl.textContent || '');
                    if (parsed.text_base_provider || parsed.provider) return parsed.text_base_provider || parsed.provider;
                    if (parsed.ui_config && parsed.ui_config.text_base_provider) return parsed.ui_config.text_base_provider;
                } catch(e) {
                    console.error('[Kardenwort] getTextBaseProvider: error parsing kardenwort-bootstrap JSON:', e);
                }
            }
            return '';
        }

        /**
         * @returns {string}
         */
        function getSessionLang() {
            var language = workspaceSessionValue(['language', 'lang'], 'session-lang');
            if (!language) {
                console.error('[Kardenwort] Missing workspace session language in bootstrap or host metadata');
                throw new Error('Missing session language in bootstrap state');
            }
            return language;
        }

        /**
         * @param {string} provider
         * @returns {string}
         */
        function formatProviderSkeletonLabel(provider) {
            var w = (window);
            if (typeof w.formatProviderSkeletonLabel === 'function') {
                return w.formatProviderSkeletonLabel(provider);
            }
            if (!provider) return "Loading...";
            var name = String(provider).trim().toLowerCase();

            var map = {
                'argos': 'Argos...',
                'google': 'Google...',
                'deepl': 'DeepL...',
                'intellifiller': 'IntelliFiller...'
            };
            if (map[name]) return map[name];
            return name.charAt(0).toUpperCase() + name.slice(1) + '...';
        }

        /**
         * @param {string} prov
         * @returns {string}
         */
        function formatProvenanceTooltip(prov) {
            var w = (window);
            if (typeof w.formatProvenanceTooltip !== 'function') throw new Error('Required canonical formatProvenanceTooltip helper is unavailable');
            return w.formatProvenanceTooltip(prov);
        }

        /**
         * @param {string} translation
         * @param {string} provenance
         * @returns {string}
         */
        function formatTranslationCellTooltip(translation, provenance) {
            var w = (window);
            if (typeof w.formatTranslationCellTooltip !== 'function') throw new Error('Required canonical formatTranslationCellTooltip helper is unavailable');
            return w.formatTranslationCellTooltip(translation, provenance);
        }

        /**
         * @param {string} sentenceText
         * @param {string} inflectedVal
         * @param {any} tokenOrder
         * @param {string} lemma
         * @returns {string}
         */
        function formatInflectedTooltip(sentenceText, inflectedVal, tokenOrder, lemma) {
            var w = (window);
            if (typeof w.formatInflectedTooltip !== 'function') throw new Error('Required canonical formatInflectedTooltip helper is unavailable');
            return w.formatInflectedTooltip(sentenceText, inflectedVal, tokenOrder, lemma);
        }

        /**
         * @param {string} lemma
         * @param {string} gender
         * @param {string} activeLang
         * @param {string} pos
         * @returns {string}
         */
        function formatLemmaTooltip(lemma, gender, activeLang, pos) {
            var w = (window);
            if (typeof w.formatLemmaTooltip !== 'function') throw new Error('Required canonical formatLemmaTooltip helper is unavailable');
            return w.formatLemmaTooltip(lemma, gender, activeLang, pos);
        }

        /**
         * @param {string} pos
         * @returns {string}
         */
        function formatPosTooltip(pos) {
            var w = (window);
            if (typeof w.formatPosTooltip !== 'function') throw new Error('Required canonical formatPosTooltip helper is unavailable');
            return w.formatPosTooltip(pos);
        }

        /**
         * @param {string} gender
         * @param {string} lemma
         * @param {string} prov
         * @returns {string}
         */
        function formatGenderTooltip(gender, lemma, prov) {
            var w = (window);
            if (typeof w.formatGenderTooltip !== 'function') throw new Error('Required canonical formatGenderTooltip helper is unavailable');
            return w.formatGenderTooltip(gender, lemma, prov);
        }

        /**
         * @param {string|undefined} gender
         * @returns {string}
         */
        function formatGenderBadge(gender) {
            var w = (window);
            if (typeof w.formatGenderBadge !== 'function') throw new Error('Required canonical formatGenderBadge helper is unavailable');
            return w.formatGenderBadge(gender);
        }

        function updateEmptySelectionState() {
            var w = (window);
            if (typeof w.updateEmptySelectionState === 'function') {
                w.updateEmptySelectionState();
            }
        }

        function syncSelectionsToCardsAndState() {
            var w = (window);
            var active = cards.find(function(card) { return card.seq_num === activeTabSeq; });
            if (active && typeof w.getSelectedRowsArray === 'function') {
                active.selected_ids = w.getSelectedRowsArray().map(String);
            }
        }

        /**
         * Extract plain text lines from legacy HTML-formatted translation strings using an inert DOMParser.
         * Never assigns untrusted text to a live DOM element's innerHTML.
         * @param {string} rawHtml
         * @returns {Array<string>}
         */
        function extractInertTextLines(rawHtml) {
            var input = String(rawHtml || '');
            if (typeof DOMParser !== 'undefined') {
                var doc = new DOMParser().parseFromString(input, 'text/html');
                if (doc && doc.body) {
                    var childDivs = doc.body.querySelectorAll('div, p');
                    if (childDivs.length > 0) {
                        var extracted = [];
                        for (var cd = 0; cd < childDivs.length; cd++) {
                            extracted.push((childDivs[cd].textContent || '').trim());
                        }
                        return extracted;
                    }
                    var brs = doc.body.querySelectorAll('br');
                    for (var b = 0; b < brs.length; b++) {
                        brs[b].replaceWith(doc.createTextNode('\n'));
                    }
                    var plain = (doc.body.textContent || '').trim();
                    return plain.replace(/\r/g, '').split('\n');
                }
            }
            return input.replace(/\r/g, '').split('\n');
        }

        /**
         * @param {string|undefined|null} tText
         * @returns {string}
         */
        function getTranslationHtml(tText) {
            var w = (window);
            if (tText && typeof tText === 'string' && tText.trim() && !isStoredTranslationFailure(tText)) {
                var clean = tText.trim();

                var lines = [];
                if (clean.indexOf('<div') !== -1 || clean.indexOf('</div') !== -1 || clean.indexOf('<p') !== -1 || clean.indexOf('<br') !== -1) {
                    lines = extractInertTextLines(clean);
                }
                if (lines.length === 0) {
                    lines = clean.replace(new RegExp(String.fromCharCode(13), 'g'), '').split(String.fromCharCode(10));
                }
                var isSingle = (typeof getTextMode === 'function' && getTextMode() === 'single');
                if (isSingle) {
                    var srcContainer = document.getElementById('source-container');
                    var srcText = srcContainer ? (srcContainer.textContent ||  (srcContainer).innerText || '') : '';
                    if (srcText.indexOf(String.fromCharCode(10)) !== -1 || srcText.indexOf(String.fromCharCode(13)) !== -1) {
                        isSingle = false;
                    }
                }
                if (isSingle) {
                    var validLines = lines.map(function(line) { return line.trim(); }).filter(function(line) { return line.length > 0; });
                    return escapeHtml(validLines.join(' '));
                }
                if (lines.length > 1) {
                    return lines.map(function(line) {
                        return '<div>' + (line ? escapeHtml(line) : '&nbsp;') + '</div>';
                    }).join('');
                }
                return escapeHtml(clean);
            }
            var isFailed = (w.AppState && (w.AppState.textTranslationFailed || w.AppState.textTranslationStatus === 'failed'));
            if ((w.AppState && (w.AppState.isFinished || isFailed)) || w._kwWatchdogResolved) {
                return '';
            }
            var pLabel = formatProviderSkeletonLabel(getTextBaseProvider());
            return '<span class="skeleton-loader kw-skeleton-cell" data-pending="true" data-testid="kw-skeleton-cell" title="' + escapeHtml(pLabel) + '">' + escapeHtml(pLabel) + '</span>';
        }

        /** @param {Array<WorkspaceCard>} [explicitCards] */
        function init(explicitCards) {
            var w = (window);

            var sessZidEl = document.getElementById('session-zid');
            var curZid = sessZidEl ? (sessZidEl.textContent ||  (sessZidEl).innerText || "").trim() : "";
            if (!curZid && w.AppState && w.AppState.bootstrap) {
                curZid = w.AppState.bootstrap.session_zid || w.AppState.bootstrap.zid || (w.AppState.bootstrap.session_data && (w.AppState.bootstrap.session_data.session_zid || w.AppState.bootstrap.session_data.zid)) || "";
            }
            if (!curZid && document.body && document.body.getAttribute('data-zid')) {
                curZid = document.body.getAttribute('data-zid') || "";
            }

            var tabTabBar = document.getElementById('workspace-tab-bar') || document.getElementById('kw-workspace-tab-bar');
            var scriptEl = document.getElementById('sentence-cards');
            var rootEl = tabTabBar || scriptEl || document.body;

            if (w._kwWorkspaceTabsInitialized && w._kwWorkspaceTabsInitializedEl === rootEl && (!curZid || w._kwWorkspaceTabsInitializedZid === curZid) && !explicitCards && cards && cards.length > 0) {
                updateNavButtons();
                return;
            }
            var preservedSeq = (curZid && w._kwWorkspaceTabsInitializedZid === curZid && activeTabSeq !== null) ? activeTabSeq : null;
            if (curZid && w._kwWorkspaceTabsInitializedZid && w._kwWorkspaceTabsInitializedZid !== curZid) {
                w._cachedSentenceCards = null;
            }
            w._kwWorkspaceTabsInitialized = true;
            w._kwWorkspaceTabsInitializedEl = rootEl;
            w._kwWorkspaceTabsInitializedZid = curZid;

            var scriptEl = document.getElementById('sentence-cards');
            var cached = explicitCards || w._cachedSentenceCards;
            if (explicitCards && explicitCards.length > 0) {
                cards = explicitCards;
            } else if (scriptEl) {
                try {
                    cards = (cached && cached.length > 0) ? cached : JSON.parse(scriptEl.textContent || scriptEl.innerText || '[]');
                } catch(e) {
                    console.error('[WorkspaceTabs] Error parsing #sentence-cards JSON:', e);
                    throw e;
                }
            } else if (cached && cached.length > 0) {
                cards = cached;
            } else if (w.AppState && w.AppState.sentenceCards) {
                cards = w.AppState.sentenceCards;
            } else if (w.AppState && w.AppState.bootstrap && w.AppState.bootstrap.sentence_cards) {
                cards = w.AppState.bootstrap.sentence_cards;
            }
            w._cachedSentenceCards = cards;
            w._kwSentenceCards = cards;

            var tabTabBar = document.getElementById('workspace-tab-bar') || document.getElementById('kw-workspace-tab-bar');
            var track = document.getElementById('kw-tab-track');
            if (tabTabBar && !tabTabBar.querySelector('.kw-tab-chip') && cards && cards.length > 1) {
                var dock = tabTabBar.querySelector('.kw-tab-dock-top');
                if (!dock) {
                    dock = document.createElement('div');
                    dock.className = 'kw-workspace-tab-bar kw-tab-dock-top';
                    dock.setAttribute('data-testid', 'kw-workspace-tab-bar');
                    tabTabBar.appendChild(dock);
                }
                if (document.body && dock.classList && dock.classList.contains('kw-tab-dock-top')) {
                    document.body.classList.add('has-dock-top');
                }
                var pBtn = (document.getElementById('kw-tab-prev'));
                if (!pBtn) {
                    pBtn = (document.createElement('button'));
                    pBtn.type = 'button';
                    pBtn.id = 'kw-tab-prev';
                    pBtn.className = 'kw-tab-nav';
                    pBtn.setAttribute('data-testid', 'kw-tab-prev');
                    pBtn.setAttribute('aria-label', 'Previous tab');
                    pBtn.disabled = true;
                    pBtn.innerHTML = '&lsaquo;';
                    dock.appendChild(pBtn);
                }
                if (!track) {
                    track = document.createElement('div');
                    track.className = 'kw-tab-track';
                    track.id = 'kw-tab-track';
                    track.setAttribute('role', 'tablist');
                    track.setAttribute('aria-label', 'Sentence cards');
                    track.setAttribute('data-testid', 'kw-tab-track');
                    dock.appendChild(track);
                }
                var nBtn = (document.getElementById('kw-tab-next'));
                if (!nBtn) {
                    nBtn = (document.createElement('button'));
                    nBtn.type = 'button';
                    nBtn.id = 'kw-tab-next';
                    nBtn.className = 'kw-tab-nav';
                    nBtn.setAttribute('data-testid', 'kw-tab-next');
                    nBtn.setAttribute('aria-label', 'Next tab');
                    nBtn.disabled = true;
                    nBtn.innerHTML = '&rsaquo;';
                    dock.appendChild(nBtn);
                }
                if (!track.querySelector('.kw-tab-chip')) {
                    var chipsHtml = [];
                    var defaultActiveIdx = resolveDefaultActiveCardIndex(
                        cards, workspaceSessionValue(['delivery_mode', 'deliveryMode'], 'delivery-mode')
                    );
                    for (var cIdx = 0; cIdx < cards.length; cIdx++) {
                        var cardItem = cards[cIdx];
                        var sSeq = cardItem.seq_num !== undefined ? cardItem.seq_num : (cIdx + 1);
                        var sIdx = cardItem.sentence_idx !== undefined ? cardItem.sentence_idx : cIdx;
                        var sLabel = cardItem.label;
                        if (!sLabel) {
                            sLabel = (sIdx === 0) ? (cards.length > 1 && cards[0].sentence_idx === 0 ? '[1]' : '1') : String(sIdx);
                        }
                        var sTitle = 'Ctrl+' + Math.min(sSeq, 9) + ': Sentence ' + (sIdx > 0 ? sIdx : 'All');
                        var activeCls = (cIdx === defaultActiveIdx) ? ' active' : '';
                        var ariaSel = (cIdx === defaultActiveIdx) ? 'true' : 'false';
                        chipsHtml.push(
                            '<button type="button" class="kw-tab-chip' + activeCls + '" data-tab-seq="' + sSeq + '" data-sentence-idx="' + sIdx + '" role="tab" aria-selected="' + ariaSel + '" data-testid="kw-tab-chip-' + sSeq + '" title="' + escapeHtml(sTitle) + '">' +
                            escapeHtml(sLabel) +
                            '</button>'
                        );
                    }
                    track.innerHTML = chipsHtml.join('');
                }
            }

            var ssrTabBar = document.getElementById('kw-workspace-tab-bar');
            if (ssrTabBar && !ssrTabBar.getAttribute('data-testid')) {
                ssrTabBar.setAttribute('data-testid', 'kw-workspace-tab-bar');
            }
            var ssrTrack = document.getElementById('kw-tab-track');
            if (ssrTrack) {
                if (!ssrTrack.getAttribute('role')) ssrTrack.setAttribute('role', 'tablist');
                if (!ssrTrack.getAttribute('aria-label')) ssrTrack.setAttribute('aria-label', 'Sentence cards');
                if (!ssrTrack.getAttribute('data-testid')) ssrTrack.setAttribute('data-testid', 'kw-tab-track');
            }
            var ssrPrev = document.getElementById('kw-tab-prev');
            if (ssrPrev) {
                if (!ssrPrev.getAttribute('data-testid')) ssrPrev.setAttribute('data-testid', 'kw-tab-prev');
                if (!ssrPrev.getAttribute('aria-label')) ssrPrev.setAttribute('aria-label', 'Previous tab');
            }
            var ssrNext = document.getElementById('kw-tab-next');
            if (ssrNext) {
                if (!ssrNext.getAttribute('data-testid')) ssrNext.setAttribute('data-testid', 'kw-tab-next');
                if (!ssrNext.getAttribute('aria-label')) ssrNext.setAttribute('aria-label', 'Next tab');
            }

            var srcContainer = document.getElementById('source-container');
            if (srcContainer && !masterSourceHtml) masterSourceHtml = srcContainer.innerHTML;

            var tabButtons = document.querySelectorAll('.kw-tab-chip');
            for (var i = 0; i < tabButtons.length; i++) {
                var chipBtn = tabButtons[i];
                var chipSeq = chipBtn.getAttribute('data-tab-seq') || String(i + 1);
                if (!chipBtn.getAttribute('role')) chipBtn.setAttribute('role', 'tab');
                if (!chipBtn.getAttribute('data-testid')) chipBtn.setAttribute('data-testid', 'kw-tab-chip-' + chipSeq);
                chipBtn.setAttribute('aria-selected', chipBtn.classList && chipBtn.classList.contains('active') ? 'true' : 'false');
                if ( (tabButtons[i])._kwBound) continue;
                 (tabButtons[i])._kwBound = true;
                (function(btn) {
                    addEvent(btn, 'click', function() {
                        var seq = parseInt(btn.getAttribute('data-tab-seq') || '1', 10);
                        switchToTab(seq);
                    });
                })(tabButtons[i]);
            }

            var prevBtn = (document.getElementById('kw-tab-prev'));
            var nextBtn = (document.getElementById('kw-tab-next'));
            if (!track) track = document.getElementById('kw-tab-track');
            if (prevBtn && track && ! (prevBtn)._kwBound) {
                 (prevBtn)._kwBound = true;
                addEvent(prevBtn, 'click', function(e) {

                    if (e && e.preventDefault) e.preventDefault();
                    if (track) track.scrollLeft -= 140;
                    updateNavButtons();
                });
            }
            if (nextBtn && track && ! (nextBtn)._kwBound) {
                 (nextBtn)._kwBound = true;
                addEvent(nextBtn, 'click', function(e) {

                    if (e && e.preventDefault) e.preventDefault();
                    if (track) track.scrollLeft += 140;
                    updateNavButtons();
                });
            }
            if (track) {
                if (!track._kwScrollBound) {
                    track._kwScrollBound = true;
                    addEvent(track, 'scroll', updateNavButtons);
                }
                if (tabTabBar && ! (tabTabBar)._kwWheelBound) {
                     (tabTabBar)._kwWheelBound = true;
                    /**
                     * @param {any} [e]
                     */
                    var handleTabWheel = function(e) {
                        e = e || window.event;
                        var delta = e.deltaY || e.deltaX || 0;
                        if (delta !== 0) {
                            if (e.preventDefault) e.preventDefault();
                            if (track) track.scrollLeft += delta;
                            updateNavButtons();
                            return false;
                        }
                    };
                    if (tabTabBar.addEventListener) {
                        tabTabBar.addEventListener('wheel', handleTabWheel, { passive: false });
                    } else {
                        addEvent(tabTabBar, 'wheel', handleTabWheel);
                    }
                }
                if (!w._kwTabResizeBound) {
                    w._kwTabResizeBound = true;
                    addEvent(window, 'resize', updateNavButtons);
                }
                if (typeof w.syncActionToolbarHeight === 'function') w.syncActionToolbarHeight();
                updateNavButtons();
            }

            var initialSeq = preservedSeq !== null ? preservedSeq : 1;
            if (preservedSeq === null) {
                var activeChip = document.querySelector('.kw-tab-chip.active');
                if (activeChip) {
                    var parsedSeq = parseInt(activeChip.getAttribute('data-tab-seq') || '', 10);
                    if (!isNaN(parsedSeq)) {
                        initialSeq = parsedSeq;
                    }
                }
            }
            activeTabSeq = initialSeq;
            w._kwActiveTabSeq = activeTabSeq;
            if (!w.AppState) w.AppState = {};
            w.AppState.selectedOccurrences = w.AppState.selectedOccurrences || {};
            w.AppState.overviewSelections = w.AppState.overviewSelections || {};
            if (cards && cards.length > 0) {
                switchToTab(initialSeq, true);
            } else if (typeof w.syncSelectionsToCardsAndState === 'function') {
                w.syncSelectionsToCardsAndState();
            }

            if (typeof w.ensureWatchdogActive === 'function') {
                w.ensureWatchdogActive('tab-init');
            }
        }

        function updateNavButtons() {
            var prevBtn = (document.getElementById('kw-tab-prev'));
            var nextBtn = (document.getElementById('kw-tab-next'));
            var track = document.getElementById('kw-tab-track');
            if (!track || !prevBtn || !nextBtn) return;
            var sl = track.scrollLeft;
            var maxScroll = track.scrollWidth - track.clientWidth;
            if (maxScroll <= 1) {
                prevBtn.disabled = true;
                nextBtn.disabled = true;
            } else {
                prevBtn.disabled = (sl <= 1);
                nextBtn.disabled = (sl >= maxScroll - 1);
            }
        }

        /**
         * @returns {number|null}
         */
        function getActiveTabSeq() {
            return activeTabSeq;
        }

        /**
         * @returns {WorkspaceCard|null}
         */
        function getActiveCard() {
            if (!cards || cards.length === 0) return null;
            for (var i = 0; i < cards.length; i++) {
                if (cards[i].seq_num === activeTabSeq) return cards[i];
            }
            return cards[0] || null;
        }

        /**
         * @returns {Array<WorkspaceCard>}
         */
        function getCards() {
            return cards;
        }

        /**
         * @param {Array<WorkspaceCard>} cardsList
         * @param {string} deliveryMode
         * @returns {number}
         */
        function resolveDefaultActiveCardIndex(cardsList, deliveryMode) {
            if (deliveryMode === 'multi_window') return 0;
            if (cardsList.length > 1 && cardsList[0].sentence_idx === 0) {
                for (var idx = 0; idx < cardsList.length; idx++) {
                    if (cardsList[idx].sentence_idx === 1 || cardsList[idx].seq_num === 2) return idx;
                }
                return 1;
            }
            return 0;
        }

        function rowIsSelected(rowId, active, selectedMap, selectedIds) {
            var ids = selectedIds || (active && active.selected_ids);
            if (ids) return ids.map(String).indexOf(rowId) !== -1;
            return !!(selectedMap && Object.prototype.hasOwnProperty.call(selectedMap, rowId));
        }

        function projectCachedRowHtml(rowHtml, isSel) {
            var holder = document.createElement('tbody');
            holder.innerHTML = rowHtml;
            var tr = holder.firstElementChild;
            if (!tr) return rowHtml;
            tr.setAttribute('data-selected', isSel ? '1' : '0');
            tr.setAttribute('data-filter-hidden', isSel ? '0' : '1');
            tr.classList.toggle('selected', Boolean(isSel));
            tr.classList.toggle('kw-row-selected', Boolean(isSel));
            return tr.outerHTML;
        }

        function syncElementAttribute(target, source, attrName) {
            var nextVal = source.getAttribute(attrName);
            if (nextVal !== null) {
                if (target.getAttribute(attrName) !== nextVal) target.setAttribute(attrName, nextVal);
            } else if (target.hasAttribute(attrName)) {
                target.removeAttribute(attrName);
            }
        }

        function syncRowAttributes(oldTr, newTr) {
            var attrs = ['class', 'data-selected', 'data-filter-hidden', 'data-occ', 'data-occurrence-targets', 'data-all-row-ids'];
            for (var i = 0; i < attrs.length; i++) {
                syncElementAttribute(oldTr, newTr, attrs[i]);
            }
        }

        function reconcileRowCell(oTd, nTd) {
            if (oTd.classList.contains('editing') || oTd.classList.contains('dirty')) return;
            var oldSkel = oTd.querySelector('.skeleton-loader, [data-pending="true"]');
            var newSkel = nTd.querySelector('.skeleton-loader, [data-pending="true"]');
            if (oldSkel && newSkel) {
                if (oldSkel.textContent !== newSkel.textContent) {
                    oldSkel.textContent = newSkel.textContent;
                    syncElementAttribute(oldSkel, newSkel, 'title');
                }
                return;
            }
            if (oTd.innerHTML !== nTd.innerHTML) {
                oTd.innerHTML = nTd.innerHTML;
                syncElementAttribute(oTd, nTd, 'data-orig-html');
                syncElementAttribute(oTd, nTd, 'data-orig-title');
            }
            syncElementAttribute(oTd, nTd, 'title');
            syncElementAttribute(oTd, nTd, 'data-provenance');
        }

        function reconcileRowInPlace(tbody, oldTr, newTr) {
            if (oldTr.children.length !== newTr.children.length) {
                if (oldTr.outerHTML !== newTr.outerHTML) tbody.replaceChild(newTr.cloneNode(true), oldTr);
                return;
            }
            syncRowAttributes(oldTr, newTr);
            for (var tdIdx = 0; tdIdx < oldTr.children.length; tdIdx++) {
                reconcileRowCell(oldTr.children[tdIdx], newTr.children[tdIdx]);
            }
        }

        function hasActiveSessionContext() {
            if (cards && cards.length > 0) return true;
            var zidEl = document.getElementById('session-zid');
            return Boolean(zidEl && (zidEl.textContent || zidEl.innerText || '').trim());
        }

        function hasResolvedSkeletonFields(wordObj) {
            if (!wordObj) return false;
            var transResolved = !wordObj.is_pending && Boolean(wordObj.translation) && String(wordObj.translation).indexOf('skeleton-loader') === -1;
            var ipaResolved = !wordObj.is_ipa_pending && Boolean(wordObj.ipa) && String(wordObj.ipa).indexOf('skeleton-loader') === -1;
            var morphResolved = !wordObj.is_morph_pending && Boolean(wordObj.morphology) && String(wordObj.morphology).indexOf('skeleton-loader') === -1;
            return transResolved || ipaResolved || morphResolved;
        }

        var OVERVIEW_FIELD_SPECS = {
            translation: {
                appKeys: ['trans', 'WordDestination', 'word_translation'],
                occKey: 'trans',
                wordKey: 'translation',
                sep: ', ',
                skipUnfinished: true
            },
            morphology: {
                appKeys: ['morphology', 'morph', 'WordSourceMorphologyAI'],
                occKey: 'morph',
                wordKey: 'morphology',
                sep: '; ',
                skipUnfinished: false
            },
            pos: {
                appKeys: ['pos', 'WordSourcePOS'],
                occKey: 'pos',
                wordKey: 'pos',
                sep: ', ',
                skipUnfinished: false
            }
        };

        function readFirstNonEmptyProp(obj, keys) {
            if (!obj || !keys) return '';
            for (var i = 0; i < keys.length; i++) {
                var raw = obj[keys[i]];
                if (raw !== undefined && raw !== null && String(raw).trim() !== '') {
                    return String(raw).trim();
                }
            }
            return '';
        }

        function findWordInCardByRowId(card, subId) {
            if (!card || Number(card.sentence_idx) === 0 || !Array.isArray(card.words)) return null;
            for (var i = 0; i < card.words.length; i++) {
                if (String(card.words[i].row_id) === subId) return card.words[i];
            }
            return null;
        }

        function findSentenceCardWordByRowId(sentenceCards, subId) {
            if (!Array.isArray(sentenceCards)) return null;
            for (var c = 0; c < sentenceCards.length; c++) {
                var hit = findWordInCardByRowId(sentenceCards[c], subId);
                if (hit) return hit;
            }
            return null;
        }

        function isAppRowLemmaMismatch(appRows, subId, parentLem) {
            if (!appRows || !appRows[subId] || !parentLem) return false;
            var subLem = (appRows[subId].lemma || '').trim().toLowerCase();
            return Boolean(subLem && subLem !== parentLem);
        }

        function readAppRowFieldValue(appRows, subId, parentLem, spec) {
            if (!appRows || !appRows[subId]) return '';
            if (isAppRowLemmaMismatch(appRows, subId, parentLem)) return '';
            return readFirstNonEmptyProp(appRows[subId], spec.appKeys);
        }

        function readOccurrenceBaselineFieldValue(wordObj, subId, aidx, occKeys, spec, sentenceCards) {
            var occData = wordObj && wordObj.occurrence_data;
            if (occData && typeof occData === 'object') {
                var entry = occData[subId] || (occKeys && aidx < occKeys.length ? occData[occKeys[aidx]] : null);
                var occVal = (entry && entry[spec.occKey] !== undefined && entry[spec.occKey] !== null)
                    ? String(entry[spec.occKey]).trim()
                    : '';
                if (occVal) return occVal;
            }
            var cardWord = findSentenceCardWordByRowId(sentenceCards, subId);
            if (cardWord && cardWord[spec.wordKey] !== undefined && cardWord[spec.wordKey] !== null) {
                return String(cardWord[spec.wordKey]).trim();
            }
            return '';
        }

        function resolveMergedOverviewFieldValues(wordObj, appRows, fieldKind, sentenceCards) {
            var spec = OVERVIEW_FIELD_SPECS[fieldKind];
            if (!spec || !wordObj || !Array.isArray(wordObj.all_row_ids) || wordObj.all_row_ids.length < 2) {
                return null;
            }
            var parentLem = (wordObj.lemma || '').trim().toLowerCase();
            var occData = wordObj.occurrence_data;
            var occKeys = (occData && typeof occData === 'object')
                ? Object.keys(occData).sort(function(a, b) { return parseInt(a, 10) - parseInt(b, 10); })
                : [];
            var fallbackCards = Array.isArray(sentenceCards) ? sentenceCards : cards;
            var vals = [];
            for (var aidx = 0; aidx < wordObj.all_row_ids.length; aidx++) {
                var subId = String(wordObj.all_row_ids[aidx]);
                if (isAppRowLemmaMismatch(appRows, subId, parentLem)) continue;
                var val = readAppRowFieldValue(appRows, subId, parentLem, spec) ||
                    readOccurrenceBaselineFieldValue(wordObj, subId, aidx, occKeys, spec, fallbackCards);
                if (!val) continue;
                if (spec.skipUnfinished && (isUnfinishedTranslationValue(val) || val === '-' || val === '--')) continue;
                if (vals.indexOf(val) === -1) vals.push(val);
            }
            return vals.length > 0 ? vals.join(spec.sep) : null;
        }

        function hasMergedAppRowOverride(wordObj, appRows, fieldKind) {
            var spec = OVERVIEW_FIELD_SPECS[fieldKind];
            if (!spec || !appRows || !wordObj || !Array.isArray(wordObj.all_row_ids) || wordObj.all_row_ids.length < 2) {
                return false;
            }
            var parentLem = (wordObj.lemma || '').trim().toLowerCase();
            for (var i = 0; i < wordObj.all_row_ids.length; i++) {
                if (readAppRowFieldValue(appRows, String(wordObj.all_row_ids[i]), parentLem, spec) !== '') {
                    return true;
                }
            }
            return false;
        }

        function applyMergedOverviewOverrides(wordObj, appRows, fallbackCards) {
            var mutated = false;
            if (hasMergedAppRowOverride(wordObj, appRows, 'translation')) {
                var mergedTr = resolveMergedOverviewFieldValues(wordObj, appRows, 'translation', fallbackCards);
                if (mergedTr && (wordObj.is_pending || wordObj.pending_provider !== null || wordObj.translation !== mergedTr)) {
                    wordObj.is_pending = false;
                    wordObj.pending_provider = null;
                    wordObj.translation = mergedTr;
                    mutated = true;
                }
            }
            if (hasMergedAppRowOverride(wordObj, appRows, 'morphology')) {
                var mergedMorph = resolveMergedOverviewFieldValues(wordObj, appRows, 'morphology', fallbackCards);
                if (mergedMorph && (wordObj.morphology !== mergedMorph || wordObj.is_morph_pending)) {
                    wordObj.morphology = mergedMorph;
                    wordObj.is_morph_pending = false;
                    mutated = true;
                }
            }
            if (hasMergedAppRowOverride(wordObj, appRows, 'pos')) {
                var mergedPos = resolveMergedOverviewFieldValues(wordObj, appRows, 'pos', fallbackCards);
                if (mergedPos && wordObj.pos !== mergedPos) {
                    wordObj.pos = mergedPos;
                    mutated = true;
                }
            }
            if (mutated) wordObj.row_html = null;
            return mutated;
        }

        function bindCardWordsToTbody(tbody, words, selectedMap, selectedIds) {
            if (!tbody || !words) return;
            var w = (window);
            var activeLang = hasActiveSessionContext() ? getSessionLang() : '';

            var htmlParts = [];
            for (var i = 0; i < words.length; i++) {
                var wordObj = words[i];
                var rIdStr = String(wordObj.row_id);
                var tOrdStr = String(wordObj.token_order !== undefined && wordObj.token_order !== null ? wordObj.token_order : rIdStr);
                var wLemNorm = (wordObj.lemma || '').trim().toLowerCase();
                var active = cards.find(function(card) { return card.seq_num === activeTabSeq; });
                var isSel = rowIsSelected(rIdStr, active, selectedMap, selectedIds);
                if (isSel) {
                    if (selectedMap) selectedMap[rIdStr] = true;
                    if (wordObj.all_row_ids) {
                        for (var a = 0; a < wordObj.all_row_ids.length; a++) {
                            if (selectedMap) selectedMap[String(wordObj.all_row_ids[a])] = true;
                        }
                    }
                }
                var appRow = null;
                if (w.AppState && w.AppState.rows) {
                    appRow = w.AppState.rows[rIdStr] || null;
                    if (!appRow && w.AppState.rows[tOrdStr]) {
                        var tokFallbackRow = w.AppState.rows[tOrdStr];
                        var tfRowId = (tokFallbackRow.row_id !== undefined && tokFallbackRow.row_id !== null && String(tokFallbackRow.row_id) !== '') ? String(tokFallbackRow.row_id) : null;
                        var tfLem = (tokFallbackRow.lemma || '').trim().toLowerCase();
                        var itemLemCheck = (wordObj.lemma || '').trim().toLowerCase();
                        var idCompatible = !tfRowId || tfRowId === rIdStr;
                        var lemCompatible = !tfLem || !itemLemCheck || tfLem === itemLemCheck;
                        if (!(Number(wordObj.sentence_idx) > 0) || (idCompatible && lemCompatible)) {
                            appRow = tokFallbackRow;
                        }
                    }
                }
                var isMergedWord = Boolean(wordObj.all_row_ids && wordObj.all_row_ids.length > 1);
                if (appRow) {
                    var appLem = (appRow.lemma || '').trim().toLowerCase();
                    var itemLem = (wordObj.lemma || '').trim().toLowerCase();
                    var appOrd = (appRow.token_order !== undefined && appRow.token_order !== null) ? String(appRow.token_order) : null;
                    var appExplicitRowId = (appRow.row_id !== undefined && appRow.row_id !== null && String(appRow.row_id) !== '') ? String(appRow.row_id) : null;
                    var rowIdOk = !appExplicitRowId || appExplicitRowId === rIdStr || !(Number(wordObj.sentence_idx) > 0);
                    var isMatchingRow = rowIdOk && (Number(wordObj.sentence_idx) > 0 && Number(appRow.sentence_idx) > 0
                        ? String(wordObj.sentence_idx) === String(appRow.sentence_idx) && appOrd === tOrdStr
                        : (appLem && itemLem && appLem === itemLem) || !appLem);
                    if (isMatchingRow) {
                        var updatedTrans;
                        if (isMergedWord && w.AppState && w.AppState.rows) {
                            updatedTrans = hasMergedAppRowOverride(wordObj, w.AppState.rows, 'translation')
                                ? resolveMergedOverviewFieldValues(wordObj, w.AppState.rows, 'translation', cards)
                                : undefined;
                            if (updatedTrans === null) {
                                var primTr = (appRow.trans !== undefined && appRow.trans !== "") ? appRow.trans : ((appRow.WordDestination !== undefined && appRow.WordDestination !== "") ? appRow.WordDestination : appRow.word_translation);
                                updatedTrans = isStoredTranslationFailure(primTr) ? primTr : undefined;
                            }
                        } else {
                            updatedTrans = (appRow.trans !== undefined && appRow.trans !== "") ? appRow.trans : ((appRow.WordDestination !== undefined && appRow.WordDestination !== "") ? appRow.WordDestination : appRow.word_translation);
                        }
                        var rowMutated = false;
                        if (updatedTrans !== undefined && updatedTrans !== "") {
                            if (isStoredTranslationFailure(updatedTrans)) {
                                if (wordObj.is_pending || (wordObj.translation && wordObj.translation.indexOf('skeleton-loader') !== -1)) {
                                    // Preserve existing skeleton loader during intermediate failover
                                } else if (!w.AppState || !w.AppState.isFinished) {
                                    var lemmaProv = (typeof w.getLemmaBaseProvider === 'function') ? w.getLemmaBaseProvider() : (getTextBaseProvider() || 'google');
                                    if (!wordObj.is_pending || wordObj.pending_provider !== lemmaProv || wordObj.translation !== '') {
                                        wordObj.is_pending = true;
                                        wordObj.pending_provider = lemmaProv;
                                        wordObj.translation = '';
                                        rowMutated = true;
                                    }
                                } else if (wordObj.is_pending || wordObj.translation !== '') {
                                    wordObj.is_pending = false;
                                    wordObj.translation = '';
                                    rowMutated = true;
                                }
                            } else if (wordObj.is_pending || wordObj.pending_provider !== null || wordObj.translation !== updatedTrans) {
                                wordObj.is_pending = false;
                                wordObj.pending_provider = null;
                                wordObj.translation = updatedTrans;
                                rowMutated = true;
                            }
                        }
                        if (appRow.lemma !== undefined && appRow.lemma !== "" && wordObj.lemma !== appRow.lemma) {
                            wordObj.lemma = appRow.lemma;
                            rowMutated = true;
                        }
                        if (appRow.ipa !== undefined && appRow.ipa !== "" && (wordObj.ipa !== appRow.ipa || wordObj.is_ipa_pending)) {
                            wordObj.ipa = appRow.ipa;
                            wordObj.is_ipa_pending = false;
                            rowMutated = true;
                        }
                        var updatedMorph = (isMergedWord && w.AppState && w.AppState.rows)
                            ? (hasMergedAppRowOverride(wordObj, w.AppState.rows, 'morphology')
                                ? resolveMergedOverviewFieldValues(wordObj, w.AppState.rows, 'morphology', cards)
                                : undefined)
                            : ((appRow.morphology !== undefined && appRow.morphology !== "") ? appRow.morphology : ((appRow.morph !== undefined && appRow.morph !== "") ? appRow.morph : appRow.WordSourceMorphologyAI));
                        if (updatedMorph !== undefined && updatedMorph !== null && updatedMorph !== "" && (wordObj.morphology !== updatedMorph || wordObj.is_morph_pending)) {
                            wordObj.morphology = updatedMorph;
                            wordObj.is_morph_pending = false;
                            rowMutated = true;
                        }
                        var updatedPos = (isMergedWord && w.AppState && w.AppState.rows)
                            ? (hasMergedAppRowOverride(wordObj, w.AppState.rows, 'pos')
                                ? resolveMergedOverviewFieldValues(wordObj, w.AppState.rows, 'pos', cards)
                                : undefined)
                            : ((appRow.pos !== undefined) ? appRow.pos : appRow.WordSourcePOS);
                        if (updatedPos !== undefined && updatedPos !== null && wordObj.pos !== updatedPos) {
                            wordObj.pos = updatedPos;
                            rowMutated = true;
                        }
                        var updatedGender = (appRow.gender !== undefined) ? appRow.gender : appRow.WordSourceGender;
                        if (updatedGender !== undefined && wordObj.gender !== updatedGender) {
                            wordObj.gender = updatedGender;
                            rowMutated = true;
                        }
                        if (appRow.provenance && wordObj.provenance !== appRow.provenance) {
                            wordObj.provenance = appRow.provenance;
                            rowMutated = true;
                        }
                        if (rowMutated) {
                            wordObj.row_html = null;
                        }
                    }
                } else if (isMergedWord && w.AppState && w.AppState.rows) {
                    applyMergedOverviewOverrides(wordObj, w.AppState.rows, cards);
                }
                if (wordObj.row_html && (wordObj.row_html.indexOf('skeleton-loader') !== -1 || wordObj.row_html.indexOf('data-pending') !== -1)) {
                    if (hasResolvedSkeletonFields(wordObj)) {
                        wordObj.row_html = null;
                    }
                }
                if (wordObj.row_html) {
                    htmlParts.push(projectCachedRowHtml(wordObj.row_html, isSel));
                } else {
                    var selAttr = isSel ? '1' : '0';
                    var hlClass = wordObj.highlight_class || 'highlight-orange';
                    if (isSel) hlClass += ' selected kw-row-selected';
                    var effectiveProv = wordObj.provenance || (appRow && appRow.provenance) || (w.AppState && w.AppState.rows && ((rIdStr && w.AppState.rows[rIdStr] && w.AppState.rows[rIdStr].provenance) || (!(Number(wordObj.sentence_idx) > 0) && tOrdStr && w.AppState.rows[tOrdStr] && w.AppState.rows[tOrdStr].provenance))) || (w.AppState && w.AppState.rowProvenances && (w.AppState.rowProvenances[rIdStr] || (!(Number(wordObj.sentence_idx) > 0) && w.AppState.rowProvenances[tOrdStr]))) || '';
                    if (effectiveProv && !wordObj.provenance) {
                        wordObj.provenance = effectiveProv;
                    }
                    if (isStoredTranslationFailure(wordObj.translation)) {
                        if (!w.AppState || !w.AppState.isFinished) {
                            var lemmaProv2 = (typeof w.getLemmaBaseProvider === 'function') ? w.getLemmaBaseProvider() : (getTextBaseProvider() || 'google');
                            wordObj.is_pending = true;
                            wordObj.pending_provider = lemmaProv2;
                            wordObj.translation = '';
                        } else {
                            wordObj.is_pending = false;
                            wordObj.translation = '';
                        }
                    }
                    var isSkel = Boolean(wordObj.is_pending);
                    var transDisplay = '';
                    if (isSkel) {
                        var effProv = wordObj.pending_provider || (typeof w.getLemmaBaseProvider === 'function' ? w.getLemmaBaseProvider() : (getTextBaseProvider() || 'google'));
                        var lLabel2 = formatProviderSkeletonLabel(effProv);
                        transDisplay = '<span class="skeleton-loader kw-skeleton-cell" data-pending="true" data-testid="kw-skeleton-cell" title="' + escapeHtml(lLabel2) + '">' + escapeHtml(lLabel2) + '</span>';
                    } else {
                        transDisplay = escapeHtml(wordObj.translation || '');
                    }
                    var isIpaSkel = Boolean(wordObj.is_ipa_pending);
                    var isMorphSkel = Boolean(wordObj.is_morph_pending);
                    var enrichLabel2 = (isIpaSkel || isMorphSkel) ? formatProviderSkeletonLabel(wordObj.enrich_pending_provider || 'intellifiller') : '';
                    var ipaDisplay = isIpaSkel
                        ? ('<span class="skeleton-loader kw-skeleton-cell" data-pending="true" data-testid="kw-skeleton-cell" title="' + escapeHtml(enrichLabel2) + '">' + escapeHtml(enrichLabel2) + '</span>')
                        : escapeHtml(wordObj.ipa || '');
                    var morphDisplay = isMorphSkel
                        ? ('<span class="skeleton-loader kw-skeleton-cell" data-pending="true" data-testid="kw-skeleton-cell" title="' + escapeHtml(enrichLabel2) + '">' + escapeHtml(enrichLabel2) + '</span>')
                        : escapeHtml(wordObj.morphology || '');
                    var posDisplay = escapeHtml(wordObj.pos || '');

                    var transClean = isSkel ? '' : String(wordObj.translation || '').trim();
                    var transTooltip = (!isSkel && transClean) ? formatTranslationCellTooltip(transClean, effectiveProv) : '';
                    var provData = effectiveProv ? (' data-provenance="' + escapeHtml(effectiveProv) + '"') : '';
                    var provTitle = transTooltip ? (' title="' + escapeHtml(transTooltip) + '"') : '';
                    var provAttr = provData + provTitle;
                    var allIdsAttr = (wordObj.all_row_ids && wordObj.all_row_ids.length > 0) ? (' data-all-row-ids="' + escapeHtml(wordObj.all_row_ids.join(',')) + '"') : '';
                    var cardSentenceText = (wordObj.sentence_text || (w.AppState ? w.AppState.sourceText : '') || '');
                    var infTooltip = wordObj.inflected_tooltip || (appRow && appRow.inflected_tooltip) || formatInflectedTooltip(cardSentenceText, wordObj.inflected || '', wordObj.token_order || rIdStr, wordObj.lemma || '');
                    var lemTooltip = formatLemmaTooltip(wordObj.lemma || '', wordObj.gender || '', activeLang, wordObj.pos || '');
                    var ipaTooltip = (!isIpaSkel && wordObj.ipa) ? wordObj.ipa : '';
                    var morphTooltip = (!isMorphSkel && wordObj.morphology) ? wordObj.morphology : '';
                    var posTooltip = formatPosTooltip(wordObj.pos || '');
                    var genTooltip = formatGenderTooltip(wordObj.gender || '', wordObj.lemma || '', effectiveProv || wordObj.provenance || '');

                    var infTitleAttr = infTooltip ? (' title="' + escapeHtml(infTooltip) + '"') : '';
                    var lemTitleAttr = lemTooltip ? (' title="' + escapeHtml(lemTooltip) + '"') : '';
                    var ipaTitleAttr = ipaTooltip ? (' title="' + escapeHtml(ipaTooltip) + '"') : '';
                    var morphTitleAttr = morphTooltip ? (' title="' + escapeHtml(morphTooltip) + '"') : '';
                    var posTitleAttr = posTooltip ? (' title="' + escapeHtml(posTooltip) + '"') : '';
                    var genTitleAttr = genTooltip ? (' title="' + escapeHtml(genTooltip) + '"') : '';

                    var occAttr = (wordObj.occurrence_data && typeof wordObj.occurrence_data === 'object' && Object.keys(wordObj.occurrence_data).length > 0)
                        ? (' data-occ="' + escapeHtml(JSON.stringify(wordObj.occurrence_data)) + '"')
                        : '';
                    var targetsAttr = wordObj.occurrence_targets
                        ? (' data-occurrence-targets="' + escapeHtml(JSON.stringify(wordObj.occurrence_targets)) + '"') : '';

                    htmlParts.push(
                        '<tr data-row-id="' + escapeHtml(rIdStr) + '"' + allIdsAttr + ' data-token-order="' + escapeHtml(tOrdStr) + '"' + occAttr + targetsAttr + ' data-sentence-idx="' + escapeHtml(String(wordObj.sentence_idx === undefined ? 1 : wordObj.sentence_idx)) + '" data-selected="' + selAttr + '" data-filter-hidden="' + (isSel ? '0' : '1') + '" data-testid="kw-lemma-row" class="' + escapeHtml(hlClass) + '">' +
                        '<td class="editable col-inflected" data-col="WordSourceInflectedForm" data-testid="kw-cell-inflected"' + infTitleAttr + '><div class="scrollable-cell">' + escapeHtml(wordObj.inflected || '') + '</div></td>' +
                        '<td class="editable col-lemma" data-col="WordSource" data-testid="kw-cell-lemma"' + lemTitleAttr + '><div class="scrollable-cell">' + escapeHtml(wordObj.lemma || '') + '</div></td>' +
                        '<td class="editable col-translation" data-col="WordDestination" data-testid="kw-cell-translation"' + provAttr + '><div class="scrollable-cell"' + provAttr + '>' + transDisplay + '</div></td>' +
                        '<td class="col-ipa" data-col="WordSourceIPA" data-testid="kw-cell-ipa"' + ipaTitleAttr + '><div class="scrollable-cell">' + ipaDisplay + '</div></td>' +
                        '<td class="col-morphology" data-col="WordSourceMorphologyAI" data-testid="kw-cell-morphology"' + morphTitleAttr + '><div class="scrollable-cell">' + morphDisplay + '</div></td>' +
                        '<td class="col-pos" data-col="WordSourcePOS" data-testid="kw-cell-pos"' + posTitleAttr + '><div class="scrollable-cell">' + posDisplay + '</div></td>' +
                        '<td class="col-gender" data-col="WordSourceGender" data-testid="kw-cell-gender"' + genTitleAttr + '><div class="scrollable-cell">' + formatGenderBadge(wordObj.gender) + '</div></td>' +
                        (wordObj.dynamic_tds || '') +
                        '</tr>'
                    );
                }
            }
            var existingTrs = tbody.querySelectorAll('tr[data-row-id]');
            var sameRowSequence = (existingTrs.length === words.length && words.length > 0);
            if (sameRowSequence) {
                for (var sr = 0; sr < words.length; sr++) {
                    var expRowId = String(words[sr].row_id);
                    var expTokOrd = String(words[sr].token_order !== undefined && words[sr].token_order !== null ? words[sr].token_order : expRowId);
                    var domRowId = existingTrs[sr].getAttribute('data-row-id');
                    var domTokOrd = existingTrs[sr].getAttribute('data-token-order') || domRowId;
                    if (domRowId !== expRowId || domTokOrd !== expTokOrd) {
                        sameRowSequence = false;
                        break;
                    }
                }
            }
            if (sameRowSequence && tbody.querySelector('.skeleton-loader') !== null) {
                var tempTbody = document.createElement('tbody');
                tempTbody.innerHTML = htmlParts.join('');
                if (tempTbody.children.length === existingTrs.length) {
                    for (var rIdx = 0; rIdx < existingTrs.length; rIdx++) {
                        reconcileRowInPlace(tbody, existingTrs[rIdx], tempTbody.children[rIdx]);
                    }
                } else {
                    tbody.innerHTML = htmlParts.join('');
                }
            } else {
                tbody.innerHTML = htmlParts.join('');
            }
            if (w.AppState && w.AppState.filterSelectedOnly) {
                var lt = document.getElementById('lemma-table');
                if (lt) addClass(lt, 'kw-filter-selected-only');
            }
            if (typeof w.rebindTableRows === 'function') {
                w.rebindTableRows(selectedIds);
            }
            if (typeof w.projectPendingEdits === 'function') w.projectPendingEdits();
            if (typeof updateEmptySelectionState === 'function') {
                updateEmptySelectionState();
            }
        }

        function buildProvenanceAttrs(prov) {
            if (!prov) return '';
            var attrs = ' data-provenance="' + escapeHtml(prov) + '"';
            var tip = formatProvenanceTooltip(prov);
            if (tip) attrs += ' title="' + escapeHtml(tip) + '"';
            return attrs;
        }

        function buildOverviewTranslationHtml(slots, slotProvs) {
            var html = [];
            for (var i = 0; i < slots.length; i++) {
                var line = (slots[i] || '').trim();
                var attrs = line ? buildProvenanceAttrs(slotProvs[i]) : '';
                html.push('<div' + attrs + '>' + (line ? escapeHtml(line) : '&nbsp;') + '</div>');
            }
            return html.join('');
        }

        function updateActiveTabTranslation() {
            var w = (window);
            var transContainer = document.getElementById('translation-container');
            if (!transContainer || !cards || cards.length === 0) return;
            for (var c = 0; c < cards.length; c++) {
                if (cards[c].seq_num === activeTabSeq) {
                    var tText = cards[c].translated_text;
                    var overviewHtml = '';
                    if (cards[c].text_result_state !== 'committed' && (!tText || !tText.trim()) && w.AppState && (w.AppState.translatedText || w.AppState.translated_text)) {
                        var rawText = w.AppState.translatedText || w.AppState.translated_text;
                        if (cards.length === 1 || activeSentenceIdx === 0) {
                            tText = rawText;
                        } else {

                            var lines = [];
                            if (rawText.indexOf('<div') !== -1 || rawText.indexOf('</div') !== -1) {
                                lines = extractInertTextLines(rawText);
                            }
                            if (lines.length === 0) {
                                lines = rawText.replace(new RegExp(String.fromCharCode(13), 'g'), '').split(String.fromCharCode(10));
                            }
                            var cleanLines = lines.map(function(l) { return l.trim(); }).filter(function(l) { return l.length > 0; });
                            var sIdx0 = (cards[c].sentence_idx !== undefined ? cards[c].sentence_idx : activeSentenceIdx) - 1;
                            if (sIdx0 >= 0 && sIdx0 < cleanLines.length) {
                                tText = cleanLines[sIdx0];
                            } else if (cleanLines.length === 1 && cards.length === 2) {
                                tText = cleanLines[0];
                            }
                        }
                    }

                    var isSingleMode = (typeof getTextMode === 'function' && getTextMode() === 'single');
                    var srcContainer = document.getElementById('source-container');
                    var srcText = srcContainer ? (srcContainer.textContent ||  (srcContainer).innerText || '') : '';
                    if (srcText.indexOf(String.fromCharCode(10)) !== -1 || srcText.indexOf(String.fromCharCode(13)) !== -1) {
                        isSingleMode = false;
                    }
                    if (activeSentenceIdx === 0 && !isSingleMode) {
                        var filledCount = 0;
                        var maxSentenceIdx = 0;
                        for (var sc = 0; sc < cards.length; sc++) {
                            var scCard = cards[sc];
                            if (!scCard) continue;
                            if (scCard.sentence_idx > maxSentenceIdx) {
                                maxSentenceIdx = scCard.sentence_idx;
                            }
                            var scTrans = scCard.translated_text;
                            if (scCard.sentence_idx > 0 && scTrans && scTrans.trim()) {
                                filledCount++;
                            }
                        }
                        if (filledCount > 1) {

                            var slots = new Array(maxSentenceIdx);
                            var slotProvs = new Array(maxSentenceIdx);
                            var hasPerBlockProv = false;
                            for (var si = 0; si < maxSentenceIdx; si++) {
                                slots[si] = "";
                                slotProvs[si] = "";
                            }
                            for (var sc2 = 0; sc2 < cards.length; sc2++) {
                                var sc2Card = cards[sc2];
                                if (!sc2Card) continue;
                                var cIdx = sc2Card.sentence_idx;
                                if (cIdx > 0 && cIdx <= maxSentenceIdx) {
                                    slots[cIdx - 1] = (sc2Card.translated_text || "").trim();
                                    var cProv = (sc2Card.text_provenance || "").trim();
                                    slotProvs[cIdx - 1] = cProv;
                                    if (cProv) hasPerBlockProv = true;
                                }
                            }
                            tText = slots.join(String.fromCharCode(10));
                            if (hasPerBlockProv) {
                                overviewHtml = buildOverviewTranslationHtml(slots, slotProvs);
                            }
                        }
                    }
                    tText = tText || '';
                    cards[c].translated_text = tText;
                    if (tText && tText.trim()) {
                        transContainer.classList.remove('skeleton-loader');
                        transContainer.removeAttribute('data-pending');
                    }
                    if (activeSentenceIdx > 0) {
                        transContainer.setAttribute('data-sentence-idx', String(activeSentenceIdx));
                        transContainer.setAttribute('data-line-idx', '0');
                    } else {
                        transContainer.removeAttribute('data-sentence-idx');
                        transContainer.removeAttribute('data-line-idx');
                    }
                    w.TranslationView.project(overviewHtml || getTranslationHtml(tText), String(activeSentenceIdx));
                    w.applyTextProvenance(transContainer);
                    break;
                }
            }
        }

        /**
         * @param {number} seqOrSentIdx
         * @param {boolean} [isImmediate]
         */
        function switchToTab(seqOrSentIdx, isImmediate) {
            if (!isImmediate && window.WorkspacePresentation && !window.WorkspacePresentation.isReady()) return;
            if (!cards || cards.length === 0) return;
            var w = (window);

            var targetCard = null;
            for (var i = 0; i < cards.length; i++) {
                if (cards[i].seq_num === seqOrSentIdx) {
                    targetCard = cards[i];
                    break;
                }
            }
            if (!targetCard) {
                for (var j = 0; j < cards.length; j++) {
                    if (cards[j].sentence_idx === seqOrSentIdx) {
                        targetCard = cards[j];
                        break;
                    }
                }
            }
            if (!targetCard) return;

            if (typeof w.commitActiveEdit === 'function') {
                w.commitActiveEdit();
            }

            if (!isImmediate && typeof w.settleActiveTokenDrag === 'function') {
                w.settleActiveTokenDrag(false);
            }

            if (typeof w.clearMVPBookmarks === 'function') {
                w.clearMVPBookmarks();
            }

            // 1. Ensure selection state is synchronized across all cards and AppState
            if (!isImmediate) syncSelectionsToCardsAndState();

            activeTabSeq = targetCard.seq_num;
            activeSentenceIdx = targetCard.sentence_idx;
            w._kwActiveTabSeq = activeTabSeq;
            if (!isImmediate && typeof w.resetRowSelectionAnchors === 'function') {
                w.resetRowSelectionAnchors();
            }

            var activeBtn = null;
            var tabButtons = document.querySelectorAll('.kw-tab-chip');
            for (var i2 = 0; i2 < tabButtons.length; i2++) {
                var bSeq = parseInt(tabButtons[i2].getAttribute('data-tab-seq') || '', 10);
                if (bSeq === activeTabSeq) {
                    addClass(tabButtons[i2], 'active');
                    tabButtons[i2].setAttribute('aria-selected', 'true');
                    activeBtn = tabButtons[i2];
                } else {
                    removeClass(tabButtons[i2], 'active');
                    tabButtons[i2].setAttribute('aria-selected', 'false');
                }
            }
            var srcContainer = document.getElementById('source-container');
            if (srcContainer) srcContainer.setAttribute('data-active-sentence', String(activeSentenceIdx));
            var transContainer = document.getElementById('translation-container');

            if (activeSentenceIdx === 0) {
                if (srcContainer) {
                    var chunks = srcContainer.querySelectorAll('.kw-sentence-chunk');
                    if (chunks.length > 0) {
                        for (var c = 0; c < chunks.length; c++) {
                             (chunks[c]).style.display = '';
                        }
                    } else {
                        var spans = srcContainer.querySelectorAll('[data-sentence-idx]');
                        for (var s = 0; s < spans.length; s++) {
                             (spans[s]).style.display = '';
                        }
                    }
                }
                if (transContainer) {
                    updateActiveTabTranslation();
                }
            } else {
                if (srcContainer) {
                    var sentStr = String(activeSentenceIdx);
                    var chunks2 = srcContainer.querySelectorAll('.kw-sentence-chunk');
                    if (chunks2.length > 0) {
                        for (var c2 = 0; c2 < chunks2.length; c2++) {
                            var chunkSentIdx = chunks2[c2].getAttribute('data-sentence-idx');
                            if (chunkSentIdx && chunkSentIdx !== sentStr) {
                                 (chunks2[c2]).style.display = 'none';
                            } else {
                                 (chunks2[c2]).style.display = '';
                            }
                        }
                    } else {
                        var spans2 = srcContainer.querySelectorAll('[data-sentence-idx]');
                        for (var s2 = 0; s2 < spans2.length; s2++) {
                            var spanSentIdx = spans2[s2].getAttribute('data-sentence-idx');
                            if (spanSentIdx && spanSentIdx !== sentStr) {
                                 (spans2[s2]).style.display = 'none';
                            } else {
                                 (spans2[s2]).style.display = '';
                            }
                        }
                    }
                }
                if (transContainer) {
                    updateActiveTabTranslation();
                }
            }

            selectedRowIdsMap = {};
            (targetCard.selected_ids || []).forEach(function(id) { selectedRowIdsMap[String(id)] = true; });
            w.AppState.activeTabSeq = activeTabSeq;
            w.AppState.activeSentenceIdx = activeSentenceIdx;

            // Dynamic viewport binding: bind active card's words into #lemma-table tbody
            var tbody = document.querySelector('#lemma-table tbody');
            if (tbody && targetCard.words && targetCard.words.length > 0) {
                bindCardWordsToTbody(tbody, targetCard.words, selectedRowIdsMap);
            } else if (tbody && targetCard.words && targetCard.words.length === 0) {
                tbody.innerHTML = '<tr class="kw-empty-table-row" data-testid="kw-empty-table-row"><td colspan="8" class="kw-empty-cell">No vocabulary words in this section</td></tr>';
                if (typeof w.rebindTableRows === 'function') {
                    w.rebindTableRows();
                }
            } else {
                var tableRows = document.querySelectorAll('#lemma-table tbody tr');
                var sentStr2 = String(activeSentenceIdx);
                for (var r = 0; r < tableRows.length; r++) {
                    if (activeSentenceIdx === 0) {
                         (tableRows[r]).style.display = '';
                    } else {
                        var rowSentIdx = tableRows[r].getAttribute('data-sentence-idx');
                         (tableRows[r]).style.display = (rowSentIdx && rowSentIdx === sentStr2) ? '' : 'none';
                    }
                }
                if (typeof w.rebindTableRows === 'function') {
                    w.rebindTableRows();
                }
            }

            if (typeof w.buildLcIndex === 'function') w.buildLcIndex();
            if (typeof w.updateBidirectionalHighlights === 'function') w.updateBidirectionalHighlights();
            if (typeof w.updateRowStyles === 'function') w.updateRowStyles();
            if (typeof w.refreshBookmarkClasses === 'function') {
                w.refreshBookmarkClasses();
            }
            if (w.AppState && w.AppState.filterSelectedOnly) {
                var lt = document.getElementById('lemma-table');
                if (lt) addClass(lt, 'kw-filter-selected-only');
                var fb = document.getElementById('kw-btn-filter-selected');
                if (fb) addClass(fb, 'btn-filter-active');
                if (typeof updateEmptySelectionState === 'function') {
                    updateEmptySelectionState();
                }
            } else {
                var lt = document.getElementById('lemma-table');
                if (lt) removeClass(lt, 'kw-filter-selected-only');
                var fb = document.getElementById('kw-btn-filter-selected');
                if (fb) removeClass(fb, 'btn-filter-active');
            }
            var sb = document.getElementById('kw-btn-same-lemma');
            if (sb && w.AppState) {
                if (w.AppState.highlightSameLemma) {
                    addClass(sb, 'active');
                } else {
                    removeClass(sb, 'active');
                }
            }
            updateFavicon(activeTabSeq);
            updateTitle(targetCard);
            if (typeof w.updateToolbarState === 'function') w.updateToolbarState();
            if (activeBtn) {
                if (activeBtn.scrollIntoView) {
                    try {
                        if (isImmediate) {
                            activeBtn.scrollIntoView({ behavior: 'auto', inline: 'nearest', block: 'nearest' });
                        } else {
                            activeBtn.scrollIntoView({ behavior: 'smooth', inline: 'nearest', block: 'nearest' });
                        }
                    } catch(e) {
                        activeBtn.scrollIntoView(false);
                    }
                }
            }
            updateNavButtons();
            if (w.forceRepaint) w.forceRepaint();

            if (!isImmediate && w.saveClientView) w.saveClientView();

            if (!isImmediate && typeof w.ensureWatchdogActive === 'function') {
                w.ensureWatchdogActive('tab-switch');
            }
        }

        function metadataReady() {
            return document.documentElement.getAttribute('data-workspace-identity') !== 'unknown';
        }

        function projectActiveMetadata() {
            var card = getActiveCard();
            if (card) { updateTitle(card); updateFavicon(card.seq_num); }
        }

        /** @param {WorkspaceCard} targetCard */
        function updateTitle(targetCard) {
            if (!metadataReady()) return;
            var w = (window);
            var lang = hasActiveSessionContext() ? getSessionLang() : '';
            var tMode = getTextMode();
            var cardTsv = (targetCard && targetCard.tsv_filename) ? targetCard.tsv_filename : '';
            if (!cardTsv) {
                if (targetCard && targetCard.zid) {
                    cardTsv = lang ? (targetCard.zid + '.' + lang + '.tsv') : String(targetCard.zid);
                } else {
                    var tsvPathEl = document.getElementById('tsv-path');
                    if (tsvPathEl) {
                        var fullPath = (tsvPathEl.textContent || tsvPathEl.innerText || '').trim();
                        cardTsv = fullPath.split(/[/\\]/).pop() || '';
                    } else if (w.AppState && w.AppState.bootstrap && w.AppState.bootstrap.tsv_filename) {
                        cardTsv = w.AppState.bootstrap.tsv_filename;
                    }
                }
            }
            var metaPart = lang && tMode ? (lang + ' (' + tMode + ')') : (lang || (tMode ? ('(' + tMode + ')') : ''));
            var title = metaPart
                ? ('Kardenwort - ' + metaPart + ' - ' + cardTsv + ' - Ready')
                : ('Kardenwort - ' + cardTsv + ' - Ready');
            if (w.projectRewordTitle) w.projectRewordTitle(title);
            else document.title = title;
        }

        /**
         * @param {number|null} seq
         */
        function updateFavicon(seq) {
            if (!metadataReady()) return;
            var num = (seq !== null && seq >= 1 && seq <= 99) ? seq : 1;
            var iconUrl = '/assets/numbers/' + num + '.ico';
            var links = document.querySelectorAll("link[rel*='icon']");
            if (links && links.length > 0) {
                for (var k = 0; k < links.length; k++) {
                     (links[k]).href = iconUrl;
                }
            } else {
                var link = document.createElement('link');
                link.rel = 'icon';
                link.type = 'image/x-icon';
                link.href = iconUrl;
                var head = document.getElementsByTagName('head')[0];
                if (head) head.appendChild(link);
            }
        }

        function nextTab() {
            if (!cards || cards.length === 0) return;
            var curIdx = 0;
            for (var i = 0; i < cards.length; i++) {
                if (cards[i].seq_num === activeTabSeq) {
                    curIdx = i;
                    break;
                }
            }
            var nextIdx = (curIdx + 1) % cards.length;
            switchToTab(cards[nextIdx].seq_num);
        }

        function prevTab() {
            if (!cards || cards.length === 0) return;
            var curIdx = 0;
            for (var i = 0; i < cards.length; i++) {
                if (cards[i].seq_num === activeTabSeq) {
                    curIdx = i;
                    break;
                }
            }
            var prevIdx = (curIdx - 1 + cards.length) % cards.length;
            switchToTab(cards[prevIdx].seq_num);
        }

        /**
         * @param {SentenceSyncPayload} sents
         */
        function updateSentences(sents) {
            if (!sents || !cards || cards.length === 0) return;
            var w = (window);
            var incomingEntries = [];
            var incomingProv = '';
            if (Array.isArray(sents)) {
                for (var i = 0; i < sents.length; i++) {
                    var s = sents[i];
                    var sIdx = (typeof s === 'object' && s !== null && s.sentence_index !== undefined) ? s.sentence_index : (i + 1);
                    var sDst = (typeof s === 'string') ? s : ((s && (s.sentence_destination || s.translation)) || "");
                    var sProv = (typeof s === 'object' && s !== null && (s.text_provenance || s.textProvenance)) || "";
                    var cleanDst = String(sDst || '').trim();
                    if (cleanDst && !isStoredTranslationFailure(cleanDst)) {
                        incomingEntries.push({ idx: Number(sIdx) || (i + 1), text: cleanDst });
                    }
                    if (!incomingProv && sProv) incomingProv = String(sProv).trim();
                    for (var c = 0; c < cards.length; c++) {
                        if (cards[c].sentence_idx === sIdx) {
                            if (cards[c].translated_text !== sDst) {
                                cards[c].translated_text = sDst;
                            }
                            if (sProv) {
                                cards[c].text_provenance = sProv;
                            }
                        }
                    }
                }
            } else if (typeof sents === 'object') {
                var sentsObj = (sents);
                var isZeroBased = (sentsObj[0] !== undefined || sentsObj['0'] !== undefined);
                for (var kRaw in sentsObj) {
                    if (Object.prototype.hasOwnProperty.call(sentsObj, kRaw)) {
                        if (kRaw === 'PADDED' || kRaw === 'FULL_TEXT') continue;
                        var num = parseInt(kRaw, 10);
                        if (isNaN(num)) continue;
                        var sIdx2 = isZeroBased ? (num + 1) : num;
                        if (sIdx2 <= 0) continue;
                        var sDst2 = typeof sentsObj[kRaw] === 'string' ? sentsObj[kRaw] : ((sentsObj[kRaw] && (sentsObj[kRaw].sentence_destination || sentsObj[kRaw].translation)) || "");
                        var sProv2 = (typeof sentsObj[kRaw] === 'object' && sentsObj[kRaw] !== null && (sentsObj[kRaw].text_provenance || sentsObj[kRaw].textProvenance)) || "";
                        var cleanDst2 = String(sDst2 || '').trim();
                        if (cleanDst2 && !isStoredTranslationFailure(cleanDst2)) {
                            incomingEntries.push({ idx: sIdx2, text: cleanDst2 });
                        }
                        if (!incomingProv && sProv2) incomingProv = String(sProv2).trim();
                        for (var c2 = 0; c2 < cards.length; c2++) {
                            if (cards[c2].sentence_idx === sIdx2) {
                                if (cards[c2].translated_text !== sDst2) {
                                    cards[c2].translated_text = sDst2;
                                }
                                if (sProv2) {
                                    cards[c2].text_provenance = sProv2;
                                }
                            }
                        }
                    }
                }
            }
            incomingEntries.sort(function(a, b) { return a.idx - b.idx; });
            var incomingParts = incomingEntries.map(function(item) { return item.text; });
            var isSingleMode = (typeof getTextMode === 'function' && getTextMode() === 'single');
            var srcContainer = document.getElementById('source-container');
            var srcText = srcContainer ? (srcContainer.textContent ||  (srcContainer).innerText || '') : '';
            if (srcText.indexOf(String.fromCharCode(10)) !== -1 || srcText.indexOf(String.fromCharCode(13)) !== -1) {
                isSingleMode = false;
            }
            for (var c3 = 0; c3 < cards.length; c3++) {
                var c3Card = cards[c3];
                if (!c3Card) continue;
                if (c3Card.sentence_idx === 0) {
                    var filledCount = 0;
                    var maxSentenceIdx = 0;
                    for (var sc = 0; sc < cards.length; sc++) {
                        var scItem = cards[sc];
                        if (!scItem) continue;
                        if (scItem.sentence_idx > maxSentenceIdx) {
                            maxSentenceIdx = scItem.sentence_idx;
                        }
                        var scTrans = scItem.translated_text;
                        if (scItem.sentence_idx > 0 && scTrans && scTrans.trim()) {
                            filledCount++;
                        }
                    }
                    var c3Trans = c3Card.translated_text;
                    if (filledCount > 1 && !isSingleMode) {

                        var slots = new Array(maxSentenceIdx);
                        for (var si = 0; si < maxSentenceIdx; si++) {
                            slots[si] = "";
                        }
                        for (var sc2 = 0; sc2 < cards.length; sc2++) {
                            var sc2Item = cards[sc2];
                            if (!sc2Item) continue;
                            var cIdx = sc2Item.sentence_idx;
                            if (cIdx > 0 && cIdx <= maxSentenceIdx) {
                                slots[cIdx - 1] = (sc2Item.translated_text || "").trim();
                            }
                        }
                        c3Card.translated_text = slots.join(String.fromCharCode(10));
                    } else if (filledCount === 1 && !isSingleMode && (!c3Trans || !c3Trans.trim())) {
                        for (var sc3 = 0; sc3 < cards.length; sc3++) {
                            var sc3Item = cards[sc3];
                            if (!sc3Item) continue;
                            var sc3Trans = sc3Item.translated_text;
                            if (sc3Item.sentence_idx > 0 && sc3Trans && sc3Trans.trim()) {
                                c3Card.translated_text = sc3Trans.trim();
                                break;
                            }
                        }
                    } else if (w.AppState && w.AppState.translatedText) {
                        c3Card.translated_text = w.AppState.translatedText;
                    } else if (incomingParts.length > 0 && (!c3Trans || !c3Trans.trim())) {
                        c3Card.translated_text = isSingleMode
                            ? incomingParts.join(' ')
                            : incomingParts.join(String.fromCharCode(10));
                    }
                    if (incomingProv && !c3Card.text_provenance) {
                        c3Card.text_provenance = incomingProv;
                    }
                    break;
                }
            }
            updateActiveTabTranslation();
        }

        function rebindActiveTab() {
            var tb = document.querySelector('#lemma-table tbody');

            var targetCard = null;
            for (var i = 0; i < cards.length; i++) {
                if (cards[i].seq_num === activeTabSeq) {
                    targetCard = cards[i];
                    break;
                }
            }
            if (tb && targetCard && targetCard.words && targetCard.words.length > 0) {
                for (var wIdx = 0; wIdx < targetCard.words.length; wIdx++) {
                    var wItem = targetCard.words[wIdx];
                    if (wItem && wItem.row_html && (wItem.row_html.indexOf('skeleton-loader') !== -1 || wItem.row_html.indexOf('data-pending') !== -1)) {
                        if (hasResolvedSkeletonFields(wItem)) {
                            wItem.row_html = null;
                        }
                    }
                }
                if (!tb.querySelector('td.editing, td.dirty')) {
                    bindCardWordsToTbody(tb, targetCard.words, selectedRowIdsMap);
                }
            }
        }

        // Public instance API
        return {
            init: init,
            switchToTab: switchToTab,
            nextTab: nextTab,
            prevTab: prevTab,
            getActiveTabSeq: getActiveTabSeq,
            getActiveCard: getActiveCard,
            projectActiveMetadata: projectActiveMetadata,
            getActiveSentenceIdx: function() { return activeSentenceIdx; },
            getCards: getCards,
            getTranslationHtml: getTranslationHtml,
            updateActiveTabTranslation: updateActiveTabTranslation,
            updateSentences: updateSentences,
            rebindActiveTab: rebindActiveTab,
            bindCardWordsToTbody: bindCardWordsToTbody,
            resolveMergedOverviewFieldValues: resolveMergedOverviewFieldValues,
            syncSelectionsToCardsAndState: syncSelectionsToCardsAndState
        };
    })();

    // Expose on global window object
     (window).WorkspaceTabs = WorkspaceTabs;
     (window).bindCardWordsToTbody = WorkspaceTabs.bindCardWordsToTbody;
     (window).resolveMergedOverviewFieldValues = WorkspaceTabs.resolveMergedOverviewFieldValues;

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = WorkspaceTabs;
    }
})();
