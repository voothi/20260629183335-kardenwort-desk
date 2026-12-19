"""E2E-02 (UC-02): Progressive skeletons, live SSE streaming, multi-tab sync, and watchdog settlement."""
from __future__ import annotations

import time

import pytest
from playwright.sync_api import expect

import kardenwort_desk as desk
from kardenwort_events import EventDispatcher
from tests.e2e.conftest import E2EWorld


@pytest.mark.smoke
def test_e2e_02_smoke_progressive_skeletons_stream_to_live_and_settle(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """UC-02 golden path: progressive skeletons paint immediately and settle live via SSE."""
    e2e_world.config.set("rendering", "display_mode", "progressive")
    e2e_world.config.set("pipeline", "progressive_text_translation", "true")
    e2e_world.config.set("triggers", "run_text_translation", "auto")
    e2e_world.config.set("triggers", "run_lemma_base_translation", "auto")

    zid = e2e_world.seed_two_sentence_session("20261215060201", empty_translations=True)
    eq = e2e_world.server.arbiter.enrichment_queue
    with eq._lock:
        eq._active_progressive_sessions[zid] = True
    try:
        e2e_world.open_desk(e2e_page, zid, wait_sse=True)

        skeletons = e2e_page.get_by_test_id("kw-skeleton-cell")
        assert skeletons.count() >= 1

        # Persist real translations to SQLite first, then stream live SSE delta + terminal stage.
        e2e_world.adapter.update_sentence_translation(zid, 1, "Дом большой.")
        e2e_world.adapter.update_sentence_translation(zid, 2, "Дерево старое.")
        e2e_world.adapter.update_word(zid, 1, 0, "word_destination", "дом")
        e2e_world.adapter.update_word(zid, 2, 0, "word_destination", "дерево")
        with eq._lock:
            eq._active_progressive_sessions.pop(zid, None)

        EventDispatcher.get_instance().publish(
            zid,
            {
                "stage": "finished",
                "status": "success",
                "translatedText": "Дом большой.\nДерево старое.",
                "sentences": [
                    {"sentence_index": 1, "sentence_destination": "Дом большой."},
                    {"sentence_index": 2, "sentence_destination": "Дерево старое."},
                ],
                "rows": {
                    "0": {"lemma": "Haus", "trans": "дом", "sentence_idx": 1, "token_order": 0},
                    "1": {"lemma": "Baum", "trans": "дерево", "sentence_idx": 2, "token_order": 0},
                },
            },
        )

        expect(e2e_page.get_by_test_id("kw-skeleton-cell")).to_have_count(0)
        expect(e2e_page.get_by_test_id("kw-translation-container")).to_contain_text("Дом большой.")
        expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("дом")

        # Cold reload preserves settled live state with zero lingering skeletons.
        e2e_world.reload_desk(e2e_page)
        expect(e2e_page.get_by_test_id("kw-skeleton-cell")).to_have_count(0)
        expect(e2e_page.get_by_test_id("kw-translation-container")).to_contain_text("Дом большой.")
        expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("дом")
    finally:
        with eq._lock:
            eq._active_progressive_sessions.pop(zid, None)


def test_e2e_02_multitab_sse_sync_and_non_destructive_orphan_cleanup(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Two tabs on the same session converge via SSE and orphan cleanup preserves completed rows."""
    e2e_world.config.set("rendering", "display_mode", "progressive")
    e2e_world.config.set("pipeline", "progressive_text_translation", "true")
    e2e_world.config.set("triggers", "run_text_translation", "auto")
    e2e_world.config.set("triggers", "run_lemma_base_translation", "auto")

    zid = e2e_world.seed_two_sentence_session("20261215060202", empty_translations=True)
    # Row 0 already has a completed translation; sentence 1 translation is still pending.
    e2e_world.adapter.update_word(zid, 1, 0, "word_destination", "дом")

    eq = e2e_world.server.arbiter.enrichment_queue
    with eq._lock:
        eq._active_progressive_sessions[zid] = True
    tab2 = e2e_page.context.new_page()
    tab2.set_default_timeout(8000)
    tab2_errors: list[str] = []
    tab2.on("pageerror", lambda err: tab2_errors.append(str(err)))
    try:
        e2e_world.open_desk(e2e_page, zid, wait_sse=True)
        e2e_world.open_desk(tab2, zid, wait_sse=True)
        expect(e2e_page.get_by_test_id("kw-skeleton-cell").first).to_be_visible()
        expect(tab2.get_by_test_id("kw-skeleton-cell").first).to_be_visible()

        e2e_world.adapter.update_sentence_translation(zid, 1, "Дом большой.")
        with eq._lock:
            eq._active_progressive_sessions.pop(zid, None)
        EventDispatcher.get_instance().publish(
            zid,
            {
                "stage": "finished",
                "status": "success",
                "translatedText": "Дом большой.",
                "sentences": [{"sentence_index": 1, "sentence_destination": "Дом большой."}],
                "rows": {},
            },
        )

        for tab in (e2e_page, tab2):
            expect(tab.get_by_test_id("kw-skeleton-cell")).to_have_count(0)
            expect(tab.get_by_test_id("kw-translation-container")).to_contain_text("Дом большой.")
            expect(tab.get_by_test_id("kw-cell-translation").first).to_have_text("дом")
    finally:
        with eq._lock:
            eq._active_progressive_sessions.pop(zid, None)
        tab2.close()
        assert tab2_errors == [], f"Unexpected tab2 pageerror(s): {tab2_errors}"


def test_e2e_02_ellipsis_translations_survive_orphan_cleanup_and_workspace_tabs_fails_fast(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Ellipsis-terminated translations survive orphan cleanup; WorkspaceTabs fails fast if uninitialized."""
    e2e_world.config.set("rendering", "display_mode", "progressive")
    e2e_world.config.set("pipeline", "progressive_text_translation", "true")
    e2e_world.config.set("triggers", "run_text_translation", "auto")
    e2e_world.config.set("triggers", "run_lemma_base_translation", "auto")

    zid = e2e_world.seed_two_sentence_session("20261215060203", empty_translations=True)
    eq = e2e_world.server.arbiter.enrichment_queue
    with eq._lock:
        eq._active_progressive_sessions[zid] = True
    try:
        e2e_world.open_desk(e2e_page, zid, wait_sse=True)

        assert e2e_page.locator('[data-testid="kw-skeleton-cell"][data-skeleton-placeholder="true"]').count() >= 1

        probe = e2e_page.evaluate(
            """() => {
                const orig = window.formatProviderSkeletonLabel;
                try {
                    window.formatProviderSkeletonLabel = undefined;
                    try {
                        window.WorkspaceTabs.getTranslationHtml({ index: 1, seq_num: 1, translated_text: '' });
                        return { threw: false, message: '' };
                    } catch (err) {
                        return { threw: true, message: String((err && err.message) || err) };
                    }
                } finally {
                    window.formatProviderSkeletonLabel = orig;
                }
            }"""
        )
        assert probe["threw"] is True, probe
        assert "Required canonical formatProviderSkeletonLabel helper is unavailable" in probe["message"]

        stop_probe = e2e_page.evaluate(
            """async () => {
                // Reset any active timers, re-arm both handles, deterministically capture an
                // in-flight status poll, stop polling before it resolves, and verify the late response is ignored.
                window.DeskWatchdog.stopPolling();
                window.startPolling(false);
                const pollTimerBeforeStop = Boolean(window._kwSkeletonPollTimer);
                const initTimerBeforeStop = Boolean(window._kwSkeletonInitialPollTimer);

                const origFetch = window.fetch;
                let releaseHeldPoll = null;
                let heldPollCount = 0;
                window.fetch = function (url, opts) {
                    if (String(url || '').includes('/session/status')) {
                        heldPollCount += 1;
                        return new Promise((resolve) => {
                            releaseHeldPoll = () => resolve({
                                ok: true,
                                status: 200,
                                headers: { get: () => 'application/json' },
                                json: async () => ({
                                    status: 'success',
                                    data: {
                                        is_finished: true,
                                        stage: 'finished',
                                        translatedText: 'STALE_POLL_OVERWRITE',
                                    },
                                }),
                                text: async () => JSON.stringify({
                                    status: 'success',
                                    data: {
                                        is_finished: true,
                                        stage: 'finished',
                                        translatedText: 'STALE_POLL_OVERWRITE',
                                    },
                                }),
                            });
                        });
                    }
                    return origFetch.apply(this, arguments);
                };
                try {
                    window._kwPollSessionStatus();
                    const pollDeadline = performance.now() + 5000;
                    for (
                        let attempt = 0;
                        attempt < 60 && heldPollCount === 0 && performance.now() < pollDeadline;
                        attempt += 1
                    ) {
                        await new Promise((r) => requestAnimationFrame(r));
                        window._kwPollSessionStatus();
                    }
                    window.DeskWatchdog.stopPolling();
                    const pollTimerAfterStop = window._kwSkeletonPollTimer;
                    const initTimerAfterStop = window._kwSkeletonInitialPollTimer;

                    const tc = document.getElementById('translation-container');
                    tc.textContent = 'Wait...';
                    tc.classList.add('skeleton-loader');
                    tc.setAttribute('data-pending', 'true');
                    tc.removeAttribute('data-skeleton-placeholder');

                    const firstCell = document.querySelector('[data-testid="kw-cell-translation"]');
                    const holder = firstCell.querySelector('.scrollable-cell') || firstCell;
                    holder.innerHTML = '<span class="skeleton-loader" data-pending="true">usw...</span>';

                    if (releaseHeldPoll) releaseHeldPoll();
                    await new Promise((r) => setTimeout(r, 0));
                    await Promise.resolve();
                    return {
                        heldPollCount,
                        pollTimerBeforeStop,
                        initTimerBeforeStop,
                        pollTimerAfterStop,
                        initTimerAfterStop,
                        tcTextAfterStalePoll: tc.textContent,
                        resolvedAfterStalePoll: Boolean(window._kwWatchdogResolved),
                    };
                } finally {
                    window.fetch = origFetch;
                }
            }"""
        )
        assert stop_probe["heldPollCount"] == 1, stop_probe
        assert stop_probe["pollTimerBeforeStop"] is True, stop_probe
        assert stop_probe["initTimerBeforeStop"] is True, stop_probe
        assert stop_probe["pollTimerAfterStop"] is None, stop_probe
        assert stop_probe["initTimerAfterStop"] is None, stop_probe
        assert stop_probe["tcTextAfterStalePoll"] == "Wait...", stop_probe
        assert stop_probe["resolvedAfterStalePoll"] is False, stop_probe

        # Persist partial ellipsis-terminated translations for sentence 1 / row 0 (leaving sentence 2 / row 1
        # pending) and mirror them onto WorkspaceTabs cards so executeCleanSkeletonStrip() ->
        # stripSkeletonPlaceholderNode() + normalizeCardSkeletons('timeout') + probePostTimeoutStatus()
        # all see truthful completed ellipsis values alongside unresolved row 1 skeletons.
        e2e_world.adapter.update_sentence_translation(zid, 1, "Wait...")
        e2e_world.adapter.update_word(zid, 1, 0, "word_destination", "usw...")
        strip_probe = e2e_page.evaluate(
            """() => {
                const cards = window.WorkspaceTabs ? window.WorkspaceTabs.getCards() : [];
                for (let i = 0; i < cards.length; i += 1) {
                    if (cards[i].seq_num === 1 || cards[i].sentence_idx === 1) {
                        cards[i].translated_text = 'Wait...';
                    }
                    const words = cards[i].words || [];
                    for (let j = 0; j < words.length; j += 1) {
                        if (String(words[j].row_id) === '0') {
                            words[j].translation = 'usw...';
                            words[j].is_pending = false;
                            words[j].row_html = null;
                        }
                    }
                }

                const ellipsisLeaf = document.createElement('span');
                ellipsisLeaf.className = 'skeleton-loader';
                ellipsisLeaf.setAttribute('data-pending', 'true');
                ellipsisLeaf.textContent = 'usw...';
                window.stripSkeletonPlaceholderNode(ellipsisLeaf);

                const placeholderLeaf = document.createElement('span');
                placeholderLeaf.className = 'skeleton-loader kw-skeleton-cell';
                placeholderLeaf.setAttribute('data-pending', 'true');
                placeholderLeaf.setAttribute('data-skeleton-placeholder', 'true');
                placeholderLeaf.textContent = 'Google...';
                window.stripSkeletonPlaceholderNode(placeholderLeaf);

                return {
                    ellipsisText: ellipsisLeaf.textContent,
                    ellipsisPending: (
                        ellipsisLeaf.classList.contains('skeleton-loader')
                        || ellipsisLeaf.hasAttribute('data-pending')
                    ),
                    placeholderText: placeholderLeaf.textContent,
                    placeholderPending: (
                        placeholderLeaf.classList.contains('skeleton-loader')
                        || placeholderLeaf.hasAttribute('data-pending')
                        || placeholderLeaf.hasAttribute('data-skeleton-placeholder')
                    ),
                };
            }"""
        )
        assert strip_probe == {
            "ellipsisText": "usw...",
            "ellipsisPending": False,
            "placeholderText": "",
            "placeholderPending": False,
        }, strip_probe

        inflight_status: set[object] = set()
        settled_status_codes: list[int] = []
        failed_status_requests: list[str] = []

        def _on_status_request(req) -> None:
            if "/session/status" in req.url:
                inflight_status.add(req)

        def _on_status_response(resp) -> None:
            if "/session/status" in resp.url:
                settled_status_codes.append(resp.status)

        def _on_status_finished(req) -> None:
            inflight_status.discard(req)

        def _on_status_failed(req) -> None:
            inflight_status.discard(req)
            if "/session/status" in req.url:
                failed_status_requests.append(f"{req.url}: {req.failure}")

        e2e_page.on("request", _on_status_request)
        e2e_page.on("response", _on_status_response)
        e2e_page.on("requestfinished", _on_status_finished)
        e2e_page.on("requestfailed", _on_status_failed)
        try:
            with e2e_page.expect_response(lambda r: "/session/status" in r.url and r.status == 200):
                e2e_page.evaluate(
                    """() => {
                        window._kwAdvanceActiveElapsedMs(120000);
                        window.cleanupOrphanSkeletons();
                    }"""
                )
            e2e_page.wait_for_function("() => Boolean(window._kwWatchdogResolved)")
            settle_deadline = time.monotonic() + 5.0
            for _ in range(300):
                if failed_status_requests or time.monotonic() >= settle_deadline:
                    break
                if len(settled_status_codes) >= 2 and not inflight_status:
                    break
                e2e_page.evaluate("() => new Promise(resolve => requestAnimationFrame(resolve))")
            e2e_page.evaluate(
                "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
            )
        finally:
            e2e_page.remove_listener("request", _on_status_request)
            e2e_page.remove_listener("response", _on_status_response)
            e2e_page.remove_listener("requestfinished", _on_status_finished)
            e2e_page.remove_listener("requestfailed", _on_status_failed)

        assert failed_status_requests == [], failed_status_requests
        assert not inflight_status, inflight_status
        assert len(settled_status_codes) >= 2 and all(code == 200 for code in settled_status_codes), (
            settled_status_codes
        )
        assert e2e_page.evaluate("() => Boolean(window._kwWatchdogResolved)") is True
        assert e2e_page.evaluate("() => Boolean(window.AppState && window.AppState.isFinished)") is False
        expect(e2e_page.get_by_test_id("kw-translation-container")).to_contain_text("Wait...")
        expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("usw...")
        expect(e2e_page.locator('[data-skeleton-placeholder="true"]')).to_have_count(0)
        expect(e2e_page.locator('.skeleton-loader, [data-pending="true"]')).to_have_count(0)
    finally:
        with eq._lock:
            eq._active_progressive_sessions.pop(zid, None)


def test_e2e_02_ssr_div_skeleton_failover_dynamic_sse_aria_and_dead_exports(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.5 Phase 3: SSR div skeleton failover zero-reflow, dynamic SSE status ARIA, zero dead exports."""
    zid = e2e_world.seed_two_sentence_session("20261216060205")
    e2e_world.open_desk(e2e_page, zid)

    # 1. rewriteSkeletonMarkup supports SSR <div class="skeleton-loader"> and preserves zero reflow
    res = e2e_page.evaluate(
        """() => {
            const rewrittenDiv = window.TranslationProviderSync.rewriteSkeletonMarkup(
                '<div class="skeleton-loader" data-pending="true" title="Google...">Google...</div>',
                'Argos...',
                'Argos'
            );
            const rewrittenNoTitle = window.TranslationProviderSync.rewriteSkeletonMarkup(
                '<div class="skeleton-loader" data-pending="true">Google...</div>',
                'Argos...',
                'Argos'
            );
            const tc = document.getElementById('translation-container');
            const ssrDiv = '<div class="skeleton-loader" data-pending="true" title="Google...">Google...</div>';
            tc.innerHTML = ssrDiv;
            const cards = window.WorkspaceTabs.getCards();
            if (cards && cards.length > 0) {
                cards[0].translated_text = ssrDiv;
            }
            const before = tc.getBoundingClientRect();
            window.updateActiveProvider('text', 'argos');
            const after = tc.getBoundingClientRect();
            const divEl = tc.querySelector('div.skeleton-loader');
            return {
                rewrittenDiv,
                rewrittenNoTitle,
                cardTrans: (cards && cards.length > 0) ? cards[0].translated_text : '',
                divText: divEl ? divEl.textContent : '',
                divTitle: divEl ? divEl.getAttribute('title') : '',
                heightDelta: Math.abs(after.height - before.height),
                deadConnectSse: typeof window._kwConnectSse,
                deadHeartbeat: typeof window._kwEnterHeartbeatFallback,
            };
        }"""
    )
    assert 'title="Argos..."' in res["rewrittenDiv"] and ">Argos...</div>" in res["rewrittenDiv"], res
    assert 'title="Argos..."' in res["rewrittenNoTitle"] and ">Argos...</div>" in res["rewrittenNoTitle"], res
    assert 'title="Argos..."' in res["cardTrans"] and ">Argos...</div>" in res["cardTrans"], res
    assert res["divText"] == "Argos..." and res["divTitle"] == "Argos...", res
    assert res["heightDelta"] < 0.01, res
    assert res["deadConnectSse"] == "undefined", res
    assert res["deadHeartbeat"] == "undefined", res

    # 2. Dynamically created #sse-status-indicator carries data-testid="kw-sse-status" and aria-live="polite"
    sse_ind = e2e_page.evaluate(
        """() => {
            const existing = document.getElementById('sse-status-indicator');
            if (existing) existing.remove();
            window.SSEBridge.disconnect();
            const created = document.getElementById('sse-status-indicator');
            return created ? {
                testId: created.getAttribute('data-testid'),
                ariaLive: created.getAttribute('aria-live'),
            } : null;
        }"""
    )
    assert sse_ind == {"testId": "kw-sse-status", "ariaLive": "polite"}, sse_ind


def test_e2e_02_opaque_origin_about_blank_initializes_without_eventsource_crash(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Opaque about:blank origin without explicit serverUrl must initialize cleanly and accept updates."""
    e2e_world.config.set("rendering", "display_mode", "progressive")
    e2e_world.config.set("pipeline", "progressive_text_translation", "true")
    e2e_world.config.set("triggers", "run_text_translation", "auto")
    e2e_world.config.set("triggers", "run_lemma_base_translation", "auto")

    zid = e2e_world.seed_two_sentence_session("20261216060206", empty_translations=True)
    html = desk.run_render_flow(
        text="Das Haus ist gross.\nDer Baum ist alt.",
        language="de",
        zid=zid,
        text_mode="multi",
        config=e2e_world.config,
        resolved_paths=e2e_world.paths,
        tsv_path=str(zid),
        read_only=True,
        spawn_children=False,
    )

    about_page = e2e_page.context.new_page()
    page_errors: list[str] = []
    about_page.on("pageerror", lambda exc: page_errors.append(str(exc)))
    try:
        about_page.set_content(html, wait_until="domcontentloaded")
        about_page.wait_for_function("() => window.__stateReady !== undefined")
        init_state = about_page.evaluate(
            """() => ({
                rebind: typeof window.rebindTableRows,
                makeEditable: typeof window.makeEditable,
                activeSse: window.SSEBridge ? window.SSEBridge.getActiveSource() : 'missing',
            })"""
        )
        assert page_errors == [], f"Unexpected opaque-origin page errors: {page_errors}"
        assert init_state == {"rebind": "function", "makeEditable": "function", "activeSse": None}, init_state

        about_page.evaluate(
            """() => window.receiveUpdate({
                stage: 'finished',
                is_finished: true,
                translatedText: 'Дом большой.\\nДерево старое.',
                sentences: [
                    { sentence_index: 1, sentence_destination: 'Дом большой.' },
                    { sentence_index: 2, sentence_destination: 'Дерево старое.' },
                ],
                rows: {
                    '0': { lemma: 'Haus', trans: 'дом', sentence_idx: 1, token_order: 0 },
                    '1': { lemma: 'Baum', trans: 'дерево', sentence_idx: 2, token_order: 0 },
                },
            })"""
        )
        assert page_errors == [], f"Unexpected errors after receiveUpdate: {page_errors}"
        expect(about_page.get_by_test_id("kw-cell-translation").first).to_have_text("дом")
    finally:
        about_page.close()


def test_e2e_02_opaque_origin_about_blank_suppresses_watchdog_polling_and_sync_failed_banner(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.7 Task 2.1: about:blank with pending skeletons skips /session/status polling and Sync failed banner."""
    e2e_world.config.set("rendering", "display_mode", "progressive")
    e2e_world.config.set("pipeline", "progressive_text_translation", "true")
    e2e_world.config.set("triggers", "run_text_translation", "auto")
    e2e_world.config.set("triggers", "run_lemma_base_translation", "auto")

    zid = e2e_world.seed_two_sentence_session("20261216060207", empty_translations=True)
    html = desk.run_render_flow(
        text="Das Haus ist gross.\nDer Baum ist alt.",
        language="de",
        zid=zid,
        text_mode="multi",
        config=e2e_world.config,
        resolved_paths=e2e_world.paths,
        tsv_path=str(zid),
        read_only=True,
        spawn_children=False,
    )

    about_page = e2e_page.context.new_page()
    page_errors: list[str] = []
    about_page.on("pageerror", lambda exc: page_errors.append(str(exc)))
    about_page.add_init_script(
        """() => {
            window.__kwRecordedFetches = [];
            const origFetch = window.fetch;
            if (typeof origFetch === 'function') {
                window.fetch = function(resource, init) {
                    const url = typeof resource === 'string'
                        ? resource
                        : (resource && resource.url) ? String(resource.url) : String(resource);
                    window.__kwRecordedFetches.push(url);
                    return origFetch.apply(this, arguments);
                };
            }
        }"""
    )
    try:
        about_page.set_content(html, wait_until="domcontentloaded")
        about_page.wait_for_function("() => window.__stateReady !== undefined")

        probe = about_page.evaluate(
            """async (sessionZid) => {
                const pendingBefore = window.countPendingSkeletons();
                document.body.setAttribute('data-web-mode', 'true');
                const guardChecks = {
                    empty: window.SSEBridge.isHttpOriginOrConfiguredBase(''),
                    nullOrigin: window.SSEBridge.isHttpOriginOrConfiguredBase('null'),
                    fileScheme: window.SSEBridge.isHttpOriginOrConfiguredBase('file://'),
                    qrcScheme: window.SSEBridge.isHttpOriginOrConfiguredBase('qrc://app'),
                    httpBase: window.SSEBridge.isHttpOriginOrConfiguredBase('http://127.0.0.1:18335'),
                };
                window.initWatchdog();
                window.ensureWatchdogActive('opaque-test');
                const sseResult = window.SSEBridge.connect(sessionZid, 'null', '');
                await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
                const indicator = document.querySelector('[data-testid="kw-sse-status"]');
                return {
                    pendingBefore,
                    guardChecks,
                    sseResult,
                    activeSse: window.SSEBridge.getActiveSource(),
                    pollTimer: Boolean(window._kwSkeletonPollTimer),
                    watchdogActive: window._kwWatchdog !== undefined,
                    fetches: window.__kwRecordedFetches || [],
                    indicatorSync: indicator ? indicator.getAttribute('data-sync') : null,
                    indicatorText: indicator ? (indicator.textContent || '') : '',
                    bodyHasSyncFailed: (document.body.innerText || '').includes('Sync failed - retry'),
                };
            }""",
            zid,
        )
        assert page_errors == [], f"Unexpected opaque-origin page errors: {page_errors}"
        assert probe["pendingBefore"] >= 1, probe
        assert probe["guardChecks"] == {
            "empty": False,
            "nullOrigin": False,
            "fileScheme": False,
            "qrcScheme": False,
            "httpBase": True,
        }, probe
        assert probe["sseResult"] is None, probe
        assert probe["activeSse"] is None, probe
        assert probe["pollTimer"] is False, probe
        assert probe["watchdogActive"] is False, probe
        status_polls = [u for u in probe["fetches"] if "/session/status" in u]
        assert status_polls == [], f"Unexpected /session/status polls on about:blank: {status_polls}"
        assert probe["indicatorSync"] != "failed", probe
        assert "Sync failed - retry" not in probe["indicatorText"], probe
        assert probe["bodyHasSyncFailed"] is False, probe
    finally:
        about_page.close()

    # Live HTTP origin continues to allow watchdog/SSE activation
    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
    http_guard = e2e_page.evaluate(
        "() => window.SSEBridge.isHttpOriginOrConfiguredBase(window.location.origin)"
    )
    assert http_guard is True


def test_e2e_02_stop_polling_unblocks_restarted_poll_and_stop_clears_state(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """stopPolling() unblocks restarted polls; DeskWatchdog.stop() resets state without cross-run timer clobbering."""
    e2e_world.config.set("rendering", "display_mode", "progressive")
    e2e_world.config.set("pipeline", "progressive_text_translation", "true")
    e2e_world.config.set("triggers", "run_text_translation", "auto")
    e2e_world.config.set("triggers", "run_lemma_base_translation", "auto")

    zid = e2e_world.seed_two_sentence_session("20261217060208", empty_translations=True)
    eq = e2e_world.server.arbiter.enrichment_queue
    with eq._lock:
        eq._active_progressive_sessions[zid] = True
    try:
        e2e_world.open_desk(e2e_page, zid, wait_sse=True)

        restart_probe = e2e_page.evaluate(
            """async () => {
                window.DeskWatchdog.stopPolling();
                const origFetch = window.fetch;
                let releaseHeldPoll = null;
                let heldPollCount = 0;
                const payload = {
                    status: 'success',
                    data: {
                        is_finished: true,
                        stage: 'finished',
                        translatedText: 'RESTARTED_POLL_APPLIED',
                        sentences: [
                            { sentence_index: 1, sentence_destination: 'RESTARTED_POLL_APPLIED' },
                        ],
                    },
                };
                window.fetch = function (url, opts) {
                    if (String(url || '').includes('/session/status')) {
                        heldPollCount += 1;
                        return new Promise((resolve) => {
                            releaseHeldPoll = () => resolve({
                                ok: true,
                                status: 200,
                                headers: { get: () => 'application/json' },
                                json: async () => payload,
                                text: async () => JSON.stringify(payload),
                            });
                        });
                    }
                    return origFetch.apply(this, arguments);
                };
                try {
                    window._kwPollSessionStatus();
                    const pollDeadline = performance.now() + 5000;
                    for (
                        let attempt = 0;
                        attempt < 60 && heldPollCount === 0 && performance.now() < pollDeadline;
                        attempt += 1
                    ) {
                        await new Promise((r) => requestAnimationFrame(r));
                        window._kwPollSessionStatus();
                    }
                    // Simulate tab hide/online restart while poll #1 is still in flight.
                    window.DeskWatchdog.stopPolling();
                    window._kwPollSessionStatus();
                    if (releaseHeldPoll) releaseHeldPoll();
                    await new Promise((r) => setTimeout(r, 0));
                    await Promise.resolve();
                    const tc = document.getElementById('translation-container');
                    return {
                        heldPollCount,
                        tcText: tc ? (tc.textContent || '') : '',
                        resolved: Boolean(window._kwWatchdogResolved),
                    };
                } finally {
                    window.fetch = origFetch;
                }
            }"""
        )
        assert restart_probe["heldPollCount"] == 1, restart_probe
        assert "RESTARTED_POLL_APPLIED" in restart_probe["tcText"], restart_probe
        assert restart_probe["resolved"] is True, restart_probe

        # Re-open the session to verify DeskWatchdog.stop() full reset and cross-generation timer isolation.
        e2e_world.open_desk(e2e_page, zid, wait_sse=True)
        stop_reset_probe = e2e_page.evaluate(
            """() => {
                const hadWatchdogBefore = window._kwWatchdog !== undefined;
                window._kwIsHeartbeat = true;
                const oldPollFn = window._kwPollSessionStatus;
                window.DeskWatchdog.stop();
                const afterStop = {
                    watchdogUndefined: window._kwWatchdog === undefined,
                    isHeartbeat: window._kwIsHeartbeat,
                    resolved: window._kwWatchdogResolved,
                    pollTimer: window._kwSkeletonPollTimer,
                    initTimer: window._kwSkeletonInitialPollTimer,
                    maxTimer: window._kwWatchdogMaxTimer,
                    unsub: window._kwWatchdogUnsubscribe,
                };
                window.initWatchdog();
                const newPollBeforeStale = window._kwSkeletonPollTimer;
                const newInitBeforeStale = window._kwSkeletonInitialPollTimer;
                oldPollFn();
                return {
                    hadWatchdogBefore,
                    afterStop,
                    newTimersActive: Boolean(newPollBeforeStale) && Boolean(newInitBeforeStale),
                    pollPreserved: window._kwSkeletonPollTimer === newPollBeforeStale,
                    initPreserved: window._kwSkeletonInitialPollTimer === newInitBeforeStale,
                };
            }"""
        )
        assert stop_reset_probe["hadWatchdogBefore"] is True, stop_reset_probe
        assert stop_reset_probe["afterStop"] == {
            "watchdogUndefined": True,
            "isHeartbeat": False,
            "resolved": False,
            "pollTimer": None,
            "initTimer": None,
            "maxTimer": None,
            "unsub": None,
        }, stop_reset_probe
        assert stop_reset_probe["newTimersActive"] is True, stop_reset_probe
        assert stop_reset_probe["pollPreserved"] is True, stop_reset_probe
        assert stop_reset_probe["initPreserved"] is True, stop_reset_probe
    finally:
        with eq._lock:
            eq._active_progressive_sessions.pop(zid, None)


def test_e2e_02_bfcache_pagehide_and_pageshow_restores_watchdog_symmetrically(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.9 Task 1.1: persisted pagehide/pageshow restores DeskWatchdog; non-persisted stays stopped."""
    e2e_world.config.set("rendering", "display_mode", "progressive")
    e2e_world.config.set("pipeline", "progressive_text_translation", "true")
    e2e_world.config.set("triggers", "run_text_translation", "auto")
    e2e_world.config.set("triggers", "run_lemma_base_translation", "auto")

    zid = e2e_world.seed_two_sentence_session("20261217060209", empty_translations=True)
    eq = e2e_world.server.arbiter.enrichment_queue
    with eq._lock:
        eq._active_progressive_sessions[zid] = True
    try:
        e2e_world.open_desk(e2e_page, zid, wait_sse=True)

        bfcache_probe = e2e_page.evaluate(
            """() => {
                const activeBefore = window._kwWatchdog !== undefined && Boolean(window._kwSkeletonPollTimer);
                const oldPollFn = window._kwPollSessionStatus;
                window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }));
                const afterPersistedHide = {
                    watchdogUndefined: window._kwWatchdog === undefined,
                    pollTimer: window._kwSkeletonPollTimer,
                    initTimer: window._kwSkeletonInitialPollTimer,
                    maxTimer: window._kwWatchdogMaxTimer,
                    unsub: window._kwWatchdogUnsubscribe,
                };
                window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
                const afterPersistedShow = {
                    watchdogActive: window._kwWatchdog !== undefined,
                    pollTimerActive: Boolean(window._kwSkeletonPollTimer),
                    unsubActive: typeof window._kwWatchdogUnsubscribe === 'function',
                    freshPollFn: window._kwPollSessionStatus !== oldPollFn,
                };
                // Non-persisted pagehide clears resume intent so a later pageshow stays stopped.
                window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: false }));
                window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
                const afterNonPersistedCycle = {
                    watchdogUndefined: window._kwWatchdog === undefined,
                    pollTimer: window._kwSkeletonPollTimer,
                    unsub: window._kwWatchdogUnsubscribe,
                };
                // Re-arm once via persisted bfcache cycle and verify live SSE settlement works after restore.
                window.initWatchdog();
                window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }));
                window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
                return {
                    activeBefore,
                    afterPersistedHide,
                    afterPersistedShow,
                    afterNonPersistedCycle,
                    restoredActive: window._kwWatchdog !== undefined && Boolean(window._kwSkeletonPollTimer),
                };
            }"""
        )
        assert bfcache_probe["activeBefore"] is True, bfcache_probe
        assert bfcache_probe["afterPersistedHide"] == {
            "watchdogUndefined": True,
            "pollTimer": None,
            "initTimer": None,
            "maxTimer": None,
            "unsub": None,
        }, bfcache_probe
        assert bfcache_probe["afterPersistedShow"] == {
            "watchdogActive": True,
            "pollTimerActive": True,
            "unsubActive": True,
            "freshPollFn": True,
        }, bfcache_probe
        assert bfcache_probe["afterNonPersistedCycle"] == {
            "watchdogUndefined": True,
            "pollTimer": None,
            "unsub": None,
        }, bfcache_probe
        assert bfcache_probe["restoredActive"] is True, bfcache_probe

        # Verify restored SSE + watchdog settle pending skeletons cleanly after bfcache pageshow.
        e2e_page.wait_for_function(
            "() => Boolean(window.SSEBridge && window.SSEBridge.getActiveSource() "
            "&& window.SSEBridge.getActiveSource().readyState === 1)"
        )
        e2e_world.adapter.update_sentence_translation(zid, 1, "Дом большой.")
        e2e_world.adapter.update_sentence_translation(zid, 2, "Дерево старое.")
        e2e_world.adapter.update_word(zid, 1, 0, "word_destination", "дом")
        e2e_world.adapter.update_word(zid, 2, 0, "word_destination", "дерево")
        with eq._lock:
            eq._active_progressive_sessions.pop(zid, None)

        EventDispatcher.get_instance().publish(
            zid,
            {
                "stage": "finished",
                "status": "success",
                "translatedText": "Дом большой.\nДерево старое.",
                "sentences": [
                    {"sentence_index": 1, "sentence_destination": "Дом большой."},
                    {"sentence_index": 2, "sentence_destination": "Дерево старое."},
                ],
                "rows": {
                    "0": {"lemma": "Haus", "trans": "дом", "sentence_idx": 1, "token_order": 0},
                    "1": {"lemma": "Baum", "trans": "дерево", "sentence_idx": 2, "token_order": 0},
                },
            },
        )
        expect(e2e_page.get_by_test_id("kw-skeleton-cell")).to_have_count(0)
        expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("дом")
        assert e2e_page.evaluate("() => Boolean(window._kwWatchdogResolved)") is True
    finally:
        with eq._lock:
            eq._active_progressive_sessions.pop(zid, None)


def test_e2e_02_timed_out_watchdog_preserves_resolved_state_across_bfcache(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.10 Task 1.1: timed-out progressive session preserves _kwWatchdogResolved across bfcache."""
    e2e_world.config.set("rendering", "display_mode", "progressive")
    e2e_world.config.set("pipeline", "progressive_text_translation", "true")
    e2e_world.config.set("triggers", "run_text_translation", "auto")
    e2e_world.config.set("triggers", "run_lemma_base_translation", "auto")

    zid = e2e_world.seed_two_sentence_session("20261217060210", empty_translations=True)
    eq = e2e_world.server.arbiter.enrichment_queue
    with eq._lock:
        eq._active_progressive_sessions[zid] = True
    try:
        e2e_world.open_desk(e2e_page, zid, wait_sse=True)
        expect(e2e_page.get_by_test_id("kw-skeleton-cell").first).to_be_visible()

        # Expire watchdog hard ceiling while session remains unfinished so executeCleanSkeletonStrip() resolves it.
        with e2e_page.expect_response(lambda r: "/session/status" in r.url and r.status == 200):
            e2e_page.evaluate(
                """() => {
                    window._kwAdvanceActiveElapsedMs(120000);
                    window._kwPollSessionStatus();
                }"""
            )
        e2e_page.wait_for_function("() => Boolean(window._kwWatchdogResolved)")
        e2e_page.evaluate(
            "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
        )
        expect(e2e_page.get_by_test_id("kw-skeleton-cell")).to_have_count(0)

        bfcache_state = e2e_page.evaluate(
            """() => {
                const finishedBefore = Boolean(window.AppState && window.AppState.isFinished);
                window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }));
                const resolvedAfterHide = Boolean(window._kwWatchdogResolved);
                window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
                return {
                    finishedBefore,
                    resolvedAfterHide,
                    resolvedAfterShow: Boolean(window._kwWatchdogResolved),
                    watchdogInactive: window._kwWatchdog === undefined && window._kwSkeletonPollTimer === null,
                    pendingAfterShow: window.countPendingSkeletons(),
                };
            }"""
        )
        assert bfcache_state == {
            "finishedBefore": False,
            "resolvedAfterHide": True,
            "resolvedAfterShow": True,
            "watchdogInactive": True,
            "pendingAfterShow": 0,
        }, bfcache_state

        # Wait for post-pageshow SSE committed recovery to settle and confirm AppState.isFinished stays False.
        expect(e2e_page.locator('[data-testid="kw-sse-status"][data-sync="synced"]')).to_have_count(1)
        assert e2e_page.evaluate(
            """() => ({
                isFinished: Boolean(window.AppState && window.AppState.isFinished),
                resolved: Boolean(window._kwWatchdogResolved),
                watchdogInactive: window._kwWatchdog === undefined && window._kwSkeletonPollTimer === null,
                pending: window.countPendingSkeletons(),
            })"""
        ) == {
            "isFinished": False,
            "resolved": True,
            "watchdogInactive": True,
            "pending": 0,
        }

        # Switching to untranslated sentence tabs must not resurrect skeleton loaders.
        e2e_page.get_by_test_id("kw-tab-chip-3").click()
        expect(e2e_page.get_by_test_id("kw-tab-chip-3")).to_have_attribute("aria-selected", "true")
        expect(e2e_page.get_by_test_id("kw-skeleton-cell")).to_have_count(0)
        e2e_page.get_by_test_id("kw-tab-chip-2").click()
        expect(e2e_page.get_by_test_id("kw-tab-chip-2")).to_have_attribute("aria-selected", "true")
        expect(e2e_page.get_by_test_id("kw-skeleton-cell")).to_have_count(0)
        assert e2e_page.evaluate(
            "() => Boolean(window._kwWatchdogResolved) && !Boolean(window.AppState && window.AppState.isFinished) "
            "&& window.countPendingSkeletons() === 0"
        )

        # Non-persisted unload still clears _kwWatchdogResolved cleanly.
        assert e2e_page.evaluate(
            """() => {
                window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: false }));
                return window._kwWatchdogResolved;
            }"""
        ) is False
    finally:
        with eq._lock:
            eq._active_progressive_sessions.pop(zid, None)


def test_e2e_02_terminal_finished_preserves_ellipsis_and_composite_coordinates(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.13 Task 3.1: receiveUpdate(finished) preserves resolved ellipsis with provenance & composite coords."""
    zid = e2e_world.seed_two_sentence_session("20261218060301")
    e2e_world.open_desk(e2e_page, zid)
    e2e_page.get_by_test_id("kw-tab-chip-1").click()
    expect(e2e_page.get_by_test_id("kw-tab-chip-1")).to_have_attribute("aria-selected", "true")
    expect(e2e_page.locator("#lemma-table tbody tr[data-row-id]")).to_have_count(2)

    result = e2e_page.evaluate(
        """() => {
            const rows = Array.from(document.querySelectorAll('#lemma-table tbody tr[data-row-id]'));
            if (rows.length < 2) throw new Error('Expected at least 2 lemma rows');
            const td0 = rows[0].querySelector('td.col-translation');
            const div0 = td0.querySelector('.scrollable-cell') || td0;
            div0.textContent = '...';
            td0.setAttribute('data-provenance', 'live:google');
            div0.setAttribute('data-provenance', 'live:google');

            const td1 = rows[1].querySelector('td.col-translation');
            const div1 = td1.querySelector('.scrollable-cell') || td1;
            div1.textContent = 'Wait...';
            td1.removeAttribute('data-provenance');
            div1.removeAttribute('data-provenance');

            // Clone row 0 for usw... (unpopulated AppState.rows) and row 1 for composite '2:0' settlement.
            const uswTr = rows[0].cloneNode(true);
            uswTr.setAttribute('data-row-id', 'usw-row-id');
            uswTr.setAttribute('data-token-order', '99');
            const uswTd = uswTr.querySelector('td.col-translation');
            const uswDiv = uswTd.querySelector('.scrollable-cell') || uswTd;
            uswDiv.textContent = 'usw...';
            uswTd.removeAttribute('data-provenance');
            uswDiv.removeAttribute('data-provenance');
            rows[0].parentElement.appendChild(uswTr);

            const synthTr = rows[1].cloneNode(true);
            synthTr.setAttribute('data-row-id', 'unmapped-row-id');
            synthTr.setAttribute('data-sentence-idx', '2');
            synthTr.setAttribute('data-token-order', '0');
            const synthTd = synthTr.querySelector('td.col-translation');
            const synthDiv = synthTd.querySelector('.scrollable-cell') || synthTd;
            synthDiv.textContent = '...';
            synthTd.setAttribute('data-provenance', '');
            synthDiv.setAttribute('data-provenance', '');
            rows[0].parentElement.appendChild(synthTr);

            // Leave AppState.rows populated ONLY with composite key '2:0' (no flat key for row 0 or synth row).
            const row0Id = rows[0].getAttribute('data-row-id');
            const row1Id = rows[1].getAttribute('data-row-id');
            window.AppState.rows = {
                '2:0': {
                    lemma: 'Baum',
                    trans: 'дерево',
                    provenance: 'live:google',
                    sentence_idx: 2,
                    token_order: 0,
                },
            };
            window.receiveUpdate({ stage: 'finished', is_finished: true });
            const readLive = id => {
                const tr = document.querySelector('#lemma-table tbody tr[data-row-id="' + id + '"]');
                if (!tr) return null;
                const td = tr.querySelector('td.col-translation');
                const div = (td && td.querySelector('.scrollable-cell')) || td;
                return {
                    text: div ? (div.textContent || '').trim() : null,
                    prov: td ? td.getAttribute('data-provenance') : null,
                };
            };
            return {
                row0: readLive(row0Id),
                row1: readLive(row1Id),
                usw: readLive('usw-row-id'),
                synth: readLive('unmapped-row-id'),
            };
        }"""
    )
    assert result == {
        "row0": {"text": "...", "prov": "live:google"},
        "row1": {"text": "Wait...", "prov": None},
        "usw": {"text": "usw...", "prov": None},
        "synth": {"text": "дерево", "prov": "live:google"},
    }, result


def test_e2e_02_post_timeout_stored_failures_and_tab_switch_never_restart_watchdog(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.13 Task 3.2: post-timeout stored failures settle without resetting _kwWatchdogResolved on tab switch."""
    e2e_world.config.set("rendering", "display_mode", "progressive")
    e2e_world.config.set("pipeline", "progressive_text_translation", "true")
    e2e_world.config.set("triggers", "run_text_translation", "auto")
    e2e_world.config.set("triggers", "run_lemma_base_translation", "auto")

    zid = e2e_world.seed_two_sentence_session("20261218060302", empty_translations=True)
    eq = e2e_world.server.arbiter.enrichment_queue
    with eq._lock:
        eq._active_progressive_sessions[zid] = True
    try:
        e2e_world.open_desk(e2e_page, zid, wait_sse=True)
        expect(e2e_page.get_by_test_id("kw-skeleton-cell").first).to_be_visible()

        # Inject stored failure markers into active DOM and an inactive card word with is_pending=false.
        e2e_page.evaluate(
            """() => {
                const td = document.querySelector('#lemma-table tbody td.col-translation');
                if (td) {
                    td.removeAttribute('data-pending');
                    const div = td.querySelector('.scrollable-cell') || td;
                    div.textContent = '[FAILED] provider timeout';
                }
                const tc = document.getElementById('translation-container');
                if (tc) {
                    tc.classList.remove('skeleton-loader');
                    tc.removeAttribute('data-pending');
                    tc.textContent = 'HTTP 429 Too Many Requests';
                }
                const cards = window.WorkspaceTabs.getCards();
                for (let i = 1; i < cards.length; i++) {
                    if (cards[i].words && cards[i].words.length > 0) {
                        cards[i].words[0].is_pending = false;
                        cards[i].words[0].translation = 'HTTP 429 Too Many Requests';
                        cards[i].words[0].row_html = null;
                    }
                }
            }"""
        )

        # Expire watchdog hard ceiling while session stays unfinished.
        with e2e_page.expect_response(lambda r: "/session/status" in r.url and r.status == 200):
            e2e_page.evaluate(
                """() => {
                    window._kwAdvanceActiveElapsedMs(120000);
                    window._kwPollSessionStatus();
                }"""
            )
        e2e_page.wait_for_function("() => window._kwWatchdogResolved === true")
        e2e_page.evaluate(
            "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
        )

        # Spy on window.initWatchdog before switching tabs and invoking ensureWatchdogActive('tab-switch').
        e2e_page.evaluate(
            """() => {
                window.__kwInitWatchdogCalls = 0;
                const origInit = window.initWatchdog;
                window.initWatchdog = function () {
                    window.__kwInitWatchdogCalls += 1;
                    return origInit.apply(this, arguments);
                };
            }"""
        )

        e2e_page.get_by_test_id("kw-tab-chip-3").click()
        expect(e2e_page.get_by_test_id("kw-tab-chip-3")).to_have_attribute("aria-selected", "true")
        e2e_page.get_by_test_id("kw-tab-chip-2").click()
        expect(e2e_page.get_by_test_id("kw-tab-chip-2")).to_have_attribute("aria-selected", "true")

        after_switch = e2e_page.evaluate(
            """() => {
                window.ensureWatchdogActive('tab-switch');
                const cards = window.WorkspaceTabs.getCards();
                const inactiveTrans = cards.slice(1).map(c => (c.words && c.words[0]) ? c.words[0].translation : null);
                return {
                    isFinished: Boolean(window.AppState && window.AppState.isFinished),
                    resolved: window._kwWatchdogResolved === true,
                    pendingCount: window.countPendingSkeletons(),
                    skeletonDomCount: document.querySelectorAll('.skeleton-loader').length,
                    initWatchdogCalls: window.__kwInitWatchdogCalls,
                    inactiveTrans,
                };
            }"""
        )
        assert after_switch["isFinished"] is False, after_switch
        assert after_switch["resolved"] is True, after_switch
        assert after_switch["pendingCount"] == 0, after_switch
        assert after_switch["skeletonDomCount"] == 0, after_switch
        assert after_switch["initWatchdogCalls"] == 0, after_switch
        assert all(t == "" for t in after_switch["inactiveTrans"] if t is not None), after_switch
    finally:
        with eq._lock:
            eq._active_progressive_sessions.pop(zid, None)


def test_e2e_02_phase3_opaque_probe_aria_cleanup_and_hidden_tab_watchdog_guard(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.13 Task 3.3: multi-card about:blank probe guard, indicator ARIA cleanup, and hidden-tab guard."""
    # 1. Multi-card completed document on about:blank (0 skeletons) must fire zero /session/status fetches.
    zid_done = e2e_world.seed_two_sentence_session("20261218060303", empty_translations=False)
    html_done = desk.run_render_flow(
        text="Das Haus ist gross.\nDer Baum ist alt.",
        language="de",
        zid=zid_done,
        text_mode="multi",
        config=e2e_world.config,
        resolved_paths=e2e_world.paths,
        tsv_path=str(zid_done),
        read_only=True,
        spawn_children=False,
    )
    about_page = e2e_page.context.new_page()
    about_errors: list[str] = []
    about_page.on("pageerror", lambda exc: about_errors.append(str(exc)))
    about_page.add_init_script(
        """() => {
            window.__kwFetches = [];
            const origFetch = window.fetch;
            if (typeof origFetch === 'function') {
                window.fetch = function(resource, init) {
                    const url = typeof resource === 'string'
                        ? resource
                        : (resource && resource.url) ? String(resource.url) : String(resource);
                    window.__kwFetches.push(url);
                    return origFetch.apply(this, arguments);
                };
            }
        }"""
    )
    try:
        about_page.set_content(html_done, wait_until="domcontentloaded")
        about_page.wait_for_function("() => window.__stateReady !== undefined")
        opaque_probe = about_page.evaluate(
            """async () => {
                await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
                return {
                    cardCount: window.WorkspaceTabs ? window.WorkspaceTabs.getCards().length : 0,
                    pending: window.countPendingSkeletons(),
                    statusFetches: (window.__kwFetches || []).filter(u => u.indexOf('/session/status') !== -1),
                };
            }"""
        )
        assert about_errors == [], about_errors
        assert opaque_probe["cardCount"] >= 2, opaque_probe
        assert opaque_probe["pending"] == 0, opaque_probe
        assert opaque_probe["statusFetches"] == [], opaque_probe
    finally:
        about_page.close()

    # 2. Dynamic #sse-status-indicator aria-live, !header failure visibility, ARIA cleanup & hidden-tab guard.
    e2e_world.config.set("rendering", "display_mode", "progressive")
    e2e_world.config.set("pipeline", "progressive_text_translation", "true")
    e2e_world.config.set("triggers", "run_text_translation", "auto")
    e2e_world.config.set("triggers", "run_lemma_base_translation", "auto")

    zid_prog = e2e_world.seed_two_sentence_session("20261218060304", empty_translations=True)
    eq = e2e_world.server.arbiter.enrichment_queue
    with eq._lock:
        eq._active_progressive_sessions[zid_prog] = True
    try:
        e2e_world.open_desk(e2e_page, zid_prog, wait_sse=True)
        expect(e2e_page.get_by_test_id("kw-skeleton-cell").first).to_be_visible()

        # Hidden-tab active watchdog must not restart when ensureWatchdogActive('tab-init') runs.
        hidden_res = e2e_page.evaluate(
            """() => {
                let initCalls = 0;
                const origInit = window.initWatchdog;
                window.initWatchdog = function () {
                    initCalls += 1;
                    return origInit.apply(this, arguments);
                };
                const origDesc = Object.getOwnPropertyDescriptor(Document.prototype, 'hidden')
                    || Object.getOwnPropertyDescriptor(document, 'hidden');
                Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
                try {
                    document.dispatchEvent(new Event('visibilitychange'));
                    const activeWhileHidden = Boolean(window.DeskWatchdog && window.DeskWatchdog.isActive());
                    const pollTimerWhileHidden = window._kwSkeletonPollTimer;
                    window.ensureWatchdogActive('tab-init');
                    return { activeWhileHidden, pollTimerWhileHidden, initCalls };
                } finally {
                    if (origDesc) Object.defineProperty(document, 'hidden', origDesc);
                    else delete document.hidden;
                    window.initWatchdog = origInit;
                    document.dispatchEvent(new Event('visibilitychange'));
                }
            }"""
        )
        assert hidden_res == {
            "activeWhileHidden": True,
            "pollTimerWhileHidden": None,
            "initCalls": 0,
        }, hidden_res

        # Force /session/status 500 to trigger updateSyncFeedback('failed', ...) without #session-header.
        def _fail_status(route):
            route.fulfill(status=500, content_type="application/json", body='{"error":"probe fail"}')

        e2e_page.route("**/session/status*", _fail_status)
        try:
            e2e_page.evaluate(
                """() => {
                    const hdr = document.getElementById('session-header');
                    if (hdr) hdr.remove();
                    const oldInd = document.getElementById('sse-status-indicator');
                    if (oldInd) oldInd.remove();
                    window._kwPollSessionStatus();
                }"""
            )
            e2e_page.wait_for_function(
                "() => { const el = document.getElementById('sse-status-indicator');"
                " return Boolean(el && el.getAttribute('data-sync') === 'failed'); }"
            )
            ind_states = e2e_page.evaluate(
                """() => {
                    const ind = document.getElementById('sse-status-indicator');
                    const onFailed = {
                        ariaLive: ind.getAttribute('aria-live'),
                        dataSync: ind.getAttribute('data-sync'),
                        role: ind.getAttribute('role'),
                        tabindex: ind.getAttribute('tabindex'),
                        ariaLabel: ind.getAttribute('aria-label'),
                        hasOnclick: typeof ind.onclick === 'function',
                        hasOnkeydown: typeof ind.onkeydown === 'function',
                        hidden: ind.hidden,
                    };
                    // Connected update while !header and data-sync='failed' must keep failure visible.
                    const es = window.SSEBridge.getActiveSource();
                    if (es && typeof es.onopen === 'function') es.onopen();
                    const afterConnected = {
                        dataSync: ind.getAttribute('data-sync'),
                        hidden: ind.hidden,
                    };
                    // Disconnect clears data-sync and all interactive ARIA/event attributes.
                    window.SSEBridge.disconnect();
                    const afterDisconnect = {
                        dataSync: ind.getAttribute('data-sync'),
                        dataSyncMsg: ind.getAttribute('data-sync-message'),
                        role: ind.getAttribute('role'),
                        tabindex: ind.getAttribute('tabindex'),
                        ariaLabel: ind.getAttribute('aria-label'),
                        onclickIsNull: ind.onclick === null,
                        onkeydownIsNull: ind.onkeydown === null,
                        hidden: ind.hidden,
                    };
                    return { onFailed, afterConnected, afterDisconnect };
                }"""
            )
            assert ind_states["onFailed"] == {
                "ariaLive": "polite",
                "dataSync": "failed",
                "role": "button",
                "tabindex": "0",
                "ariaLabel": "Retry session synchronization",
                "hasOnclick": True,
                "hasOnkeydown": True,
                "hidden": False,
            }, ind_states
            assert ind_states["afterConnected"] == {
                "dataSync": "failed",
                "hidden": False,
            }, ind_states
            assert ind_states["afterDisconnect"] == {
                "dataSync": None,
                "dataSyncMsg": None,
                "role": None,
                "tabindex": None,
                "ariaLabel": None,
                "onclickIsNull": True,
                "onkeydownIsNull": True,
                "hidden": True,
            }, ind_states
        finally:
            e2e_page.unroute("**/session/status*", _fail_status)
    finally:
        with eq._lock:
            eq._active_progressive_sessions.pop(zid_prog, None)
