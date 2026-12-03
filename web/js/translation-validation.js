/**
 * @file translation-validation.js
 * Canonical stored translation failure and unfinished-translation classifiers
 * mirroring kardenwort_translation_validation.py without broad substring matching.
 */
(function () {
    'use strict';

    var EXACT_HTTP_429_RE = /^HTTP\s+429\s+Too\s+Many\s+Requests$/i;
    var PROVIDER_HTTP_429_RE = /^Error\s+calling\s+[^\r\n]*\bHTTP\s+429\b[^\r\n]*$/i;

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

    /** @param {Element|string|null|undefined} cell @param {string=} raw @returns {boolean} */
    function isUnfinishedTranslationText(cell, raw) {
        if (arguments.length === 1) {
            return isUnfinishedTranslationValue(cell);
        }
        var text = typeof raw === 'string' ? raw.trim() : '';
        if (!text || text.indexOf('skeleton-loader') !== -1 || isStoredTranslationFailure(text)) {
            return true;
        }
        if (text.slice(-3) !== '...') return false;
        return !(
            cell &&
            ((cell.hasAttribute && cell.hasAttribute('data-provenance')) ||
                (cell.querySelector && cell.querySelector('[data-provenance]')))
        );
    }

    var api = {
        isStoredRateLimitFailure: isStoredRateLimitFailure,
        isStoredTranslationFailure: isStoredTranslationFailure,
        isUnfinishedTranslationValue: isUnfinishedTranslationValue,
        isUnfinishedTranslationText: isUnfinishedTranslationText
    };

    var w = (typeof window !== 'undefined' ? window : null);
    if (w) {
        w.TranslationValidation = api;
        w.isStoredRateLimitFailure = isStoredRateLimitFailure;
        w.isStoredTranslationFailure = isStoredTranslationFailure;
        w.isUnfinishedTranslationValue = isUnfinishedTranslationValue;
        w.isUnfinishedTranslationText = isUnfinishedTranslationText;
    }

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;
    }
})();
