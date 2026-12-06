"""Real HTTP + Playwright contract tests for cross-tab multiplexed SSE hub.

Eliminates Chromium's 6-connection-per-origin HTTP/1.1 exhaustion across open tabs
by sharing one leader-elected SSE connection via Web Locks + BroadcastChannel.
"""
import http.client
import json
import threading
import time
import urllib.parse

from playwright.sync_api import expect

import kardenwort_desk as desk
from kardenwort_events import EventDispatcher
import kardenwort_progressive_completion as progressive
from tests.release_projection_support import checked_controller as running_controller  # noqa: F401
from tests.toolbar_test_support import with_translation_skeleton
from tests.test_frontend_sse_lifecycle_contracts import _serve_minimal_sse_harness
from tests.test_progressive_sse_deduplication import (
    TOKEN,
    _cleanup_page_streams,
    _configure_sqlite_world,
    _post_json,
    _seed_session,
    subscriber_barrier,  # noqa: F401
)


def test_event_dispatcher_multiplex_stream_routing_dynamic_updates_and_cleanup():
    dispatcher = EventDispatcher()
    q = dispatcher.register_stream("stream-1", ["Z1", "Z2", "Z1"])
    assert dispatcher.has_subscribers("Z1") is True
    assert dispatcher.has_subscribers("Z2") is True
    assert dispatcher.has_subscribers("Z3") is False

    dispatcher.publish("Z1", {"stage": "enrichment", "marker": "m1"})
    dispatcher.publish("Z2", {"stage": "translated_text", "marker": "m2"})
    ev1 = q.get_nowait()
    ev2 = q.get_nowait()
    assert ev1["session_zid"] == "Z1" and ev1["marker"] == "m1"
    assert ev2["session_zid"] == "Z2" and ev2["marker"] == "m2"

    assert dispatcher.update_stream_sessions("stream-1", ["Z2", "Z3"]) is True
    assert dispatcher.has_subscribers("Z1") is False
    assert dispatcher.has_subscribers("Z2") is True
    assert dispatcher.has_subscribers("Z3") is True

    dispatcher.publish("Z1", {"marker": "ignored"})
    assert q.empty()
    dispatcher.publish("Z3", {"marker": "m3"})
    ev3 = q.get_nowait()
    assert ev3["session_zid"] == "Z3" and ev3["marker"] == "m3"

    dispatcher.unregister_stream("stream-1", q)
    assert dispatcher.has_subscribers("Z2") is False
    assert dispatcher.has_subscribers("Z3") is False
    assert dispatcher.update_stream_sessions("stream-1", ["Z2"]) is False


def test_event_dispatcher_publish_global_deduplicates_multiplex_queue():
    dispatcher = EventDispatcher()
    q_mux = dispatcher.register_stream("stream-global", ["Z1", "Z2", "Z3"])
    q_single = dispatcher.register("Z4")

    dispatcher.publish_global({"type": "preferences_updated", "preferences": {"values": {"theme": "light"}}})
    assert q_mux.qsize() == 1
    assert q_single.qsize() == 1
    assert q_mux.get_nowait()["type"] == "preferences_updated"
    single_ev = q_single.get_nowait()
    assert single_ev["type"] == "preferences_updated"
    assert single_ev["session_zid"] == "Z4"


def test_event_dispatcher_multiplex_overflow_emits_stream_scoped_resync():
    dispatcher = EventDispatcher()
    q_mux = dispatcher.register_stream("stream-ov", ["Z1", "Z2"])
    q_single = dispatcher.register("Z3")

    for i in range(1005):
        dispatcher.publish("Z1" if i % 2 == 0 else "Z2", {"seq": i})
        dispatcher.publish("Z3", {"seq": i})

    assert q_mux.qsize() == 1
    assert q_single.qsize() == 1
    mux_ev = q_mux.get_nowait()
    single_ev = q_single.get_nowait()
    assert mux_ev["type"] == "resync_required" and mux_ev.get("scope") == "stream"
    assert single_ev == {"type": "resync_required", "session_zid": "Z3"}


def test_multiplex_sse_endpoint_and_subscriptions_api_contracts(tmp_path, running_controller):
    url, server, adapter = running_controller
    _configure_sqlite_world(server, adapter, tmp_path)
    parsed = urllib.parse.urlsplit(url)
    dispatcher = EventDispatcher.get_instance()

    # Negative validation contracts on POST /api/v1/events/subscriptions
    st_unauth, _ = _post_json(url, "/api/v1/events/subscriptions", {"stream_id": "s1", "sessions": ["Z1"]}, token="wrong")
    assert st_unauth == 403

    conn_check = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    try:
        conn_check.request("GET", "/api/v1/events/subscriptions", headers={"X-API-Token": TOKEN})
        assert conn_check.getresponse().status == 405
    finally:
        conn_check.close()

    st_bad_id, _ = _post_json(url, "/api/v1/events/subscriptions", {"stream_id": "bad stream!", "sessions": ["Z1"]})
    assert st_bad_id == 400

    st_too_many, _ = _post_json(
        url,
        "/api/v1/events/subscriptions",
        {"stream_id": "s-limit", "sessions": [f"Z{i}" for i in range(257)]},
    )
    assert st_too_many == 400

    st_missing, _ = _post_json(url, "/api/v1/events/subscriptions", {"stream_id": "unknown-stream", "sessions": ["Z1"]})
    assert st_missing == 404

    # Live multiplexed SSE GET + dynamic POST subscription update
    stream_id = "st-http-contract-1"
    unregistered = threading.Event()
    orig_unregister_stream = dispatcher.unregister_stream

    def _tracked_unregister_stream(sid, q):
        try:
            return orig_unregister_stream(sid, q)
        finally:
            if sid == stream_id:
                unregistered.set()

    dispatcher.unregister_stream = _tracked_unregister_stream
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    resp = None
    try:
        conn.request(
            "GET",
            f"/api/v1/events?session=20261205000001&stream_id={stream_id}&sessions=20261205000001,20261205000002",
            headers={"X-API-Token": TOKEN, "Accept": "text/event-stream"},
        )
        resp = conn.getresponse()
        assert resp.status == 200

        first_line = resp.fp.readline().decode("utf-8").strip()
        assert first_line.startswith("data:")
        connected = json.loads(first_line[5:].strip())
        assert connected["type"] == "connected"
        assert connected["stream_id"] == stream_id
        assert connected["sessions"] == ["20261205000001", "20261205000002"]
        resp.fp.readline()  # blank line delimiter

        st_ok, body_ok = _post_json(
            url,
            "/api/v1/events/subscriptions",
            {"stream_id": stream_id, "sessions": ["20261205000002", "20261205000003"]},
        )
        assert st_ok == 200, body_ok
        assert not dispatcher.has_subscribers("20261205000001")
        assert dispatcher.has_subscribers("20261205000002")
        assert dispatcher.has_subscribers("20261205000003")

        dispatcher.publish("20261205000003", {"stage": "enrichment", "marker": "http-mux-z3"})
        ev_line = resp.fp.readline().decode("utf-8").strip()
        while ev_line == "" or ev_line.startswith(":"):
            ev_line = resp.fp.readline().decode("utf-8").strip()
        ev_payload = json.loads(ev_line[5:].strip())
        assert ev_payload["session_zid"] == "20261205000003"
        assert ev_payload["marker"] == "http-mux-z3"
    finally:
        if resp is not None:
            resp.close()
        conn.close()
        try:
            deadline = time.monotonic() + 5.0
            while not unregistered.is_set() and dispatcher.has_subscribers("20261205000003"):
                dispatcher.publish("20261205000003", {"type": "ping"})
                if unregistered.wait(0.02):
                    break
                if time.monotonic() >= deadline:
                    raise AssertionError("Multiplexed stream did not unregister")
            assert not dispatcher.has_subscribers("20261205000003"), "Multiplexed stream did not unregister"
        finally:
            dispatcher.unregister_stream = orig_unregister_stream


def test_eight_simultaneous_tabs_share_single_sse_connection_without_http11_deadlock(
    page, tmp_path, running_controller, subscriber_barrier
):
    """8 open tabs in one Chromium context must share 1 SSE connection and never deadlock."""
    url, server, adapter = running_controller
    _configure_sqlite_world(server, adapter, tmp_path)
    zids = [f"2026120510000{i}" for i in range(1, 9)]
    for zid in zids:
        _seed_session(server, adapter, zid, pending=False)

    pages = [page] + [page.context.new_page() for _ in range(7)]
    sse_http_requests = []
    pages[0].context.on(
        "request",
        lambda req: sse_http_requests.append(req.url) if "/api/v1/events?" in req.url else None,
    )

    try:
        for p, zid in zip(pages, zids):
            p.set_default_timeout(8000)
            p.goto(f"{url}/?session_zid={zid}&seq_num=1", wait_until="domcontentloaded")

        for p in pages:
            p.wait_for_function("() => document.getElementById('sse-status-indicator')?.dataset.sync === 'synced'")
            p.evaluate(
                """() => {
                    window.__muxEvents = [];
                    window.SSEBridge.subscribe(ev => window.__muxEvents.push(ev));
                }"""
            )

        roles = [p.evaluate("() => window.SSEBridge.getMultiplexRole()") for p in pages]
        assert roles.count("leader") == 1, f"Expected exactly 1 leader across 8 tabs, got {roles}"
        assert roles.count("follower") == 7, f"Expected 7 followers across 8 tabs, got {roles}"

        dispatcher = EventDispatcher.get_instance()
        assert len(dispatcher._streams) == 1, f"Expected 1 active multiplexed stream, got {len(dispatcher._streams)}"
        assert len(sse_http_requests) == 1, f"Expected 1 SSE GET across 8 tabs, got {sse_http_requests}"
        for zid in zids:
            assert subscriber_barrier.wait_for_count(zid, lambda n: n == 1) == 1

        # Verify strict session-scoped routing to matching tabs only.
        dispatcher.publish(zids[0], {"stage": "enrichment", "marker": "probe-z1"})
        dispatcher.publish(zids[-1], {"stage": "enrichment", "marker": "probe-z8"})
        pages[0].wait_for_function("() => window.__muxEvents.some(e => e.marker === 'probe-z1')")
        pages[-1].wait_for_function("() => window.__muxEvents.some(e => e.marker === 'probe-z8')")
        assert not any(e.get("marker") == "probe-z8" for e in pages[0].evaluate("() => window.__muxEvents"))
        assert not any(e.get("marker") == "probe-z1" for e in pages[-1].evaluate("() => window.__muxEvents"))

        # Verify global preferences broadcast reaches both leader and followers once.
        pref_status, pref_body = _post_json(
            url,
            "/api/v1/config",
            {"key": "highlight_same_lemma", "value": "true", "expected_revision": 0},
        )
        assert pref_status == 200, pref_body
        for p in (pages[0], pages[4], pages[-1]):
            p.wait_for_function("() => Boolean(window.__CONFIG__ && window.__CONFIG__.highlight_same_lemma === true)")

        # Verify remaining HTTP/1.1 connection slots stay free for mutations from Tab 8.
        save_status = pages[-1].evaluate(
            """async (zid) => {
                const resp = await fetch('/session/save', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json', 'X-API-Token': window.getApiToken()},
                    body: JSON.stringify({
                        session_zid: zid,
                        language: 'de',
                        deltas: [{row_id: 0, token_order: 0, sentence_idx: 1, column: 'DeskSelected', value: '1'}]
                    })
                });
                return resp.status;
            }""",
            zids[-1],
        )
        assert save_status == 200
    finally:
        for p in reversed(pages):
            _cleanup_page_streams(p)
            if p is not page and not p.is_closed():
                p.close()
        for zid in zids:
            subscriber_barrier.flush_closed_peers(zid, 0)


def test_leader_tab_close_promotes_follower_and_preserves_multiplex_delivery(
    page, tmp_path, running_controller, subscriber_barrier
):
    """Closing the leader tab promotes one follower immediately and drops closed ZID."""
    url, server, adapter = running_controller
    _configure_sqlite_world(server, adapter, tmp_path)
    zids = ["20261205200001", "20261205200002", "20261205200003"]
    for zid in zids:
        _seed_session(server, adapter, zid, pending=False)

    pages = [page, page.context.new_page(), page.context.new_page()]
    try:
        for p, zid in zip(pages, zids):
            p.set_default_timeout(8000)
            p.goto(f"{url}/?session_zid={zid}&seq_num=1", wait_until="domcontentloaded")
            p.wait_for_function("() => document.getElementById('sse-status-indicator')?.dataset.sync === 'synced'")
            p.evaluate(
                """() => {
                    window.__failoverEvents = [];
                    window.SSEBridge.subscribe(ev => window.__failoverEvents.push(ev));
                }"""
            )

        roles = [p.evaluate("() => window.SSEBridge.getMultiplexRole()") for p in pages]
        leader_idx = roles.index("leader")
        closed_zid = zids[leader_idx]
        survivors = [(p, z) for i, (p, z) in enumerate(zip(pages, zids)) if i != leader_idx]

        pages[leader_idx].close()
        dispatcher = EventDispatcher.get_instance()
        assert subscriber_barrier.flush_closed_peers(closed_zid, 0) == 0

        for p, _ in survivors:
            p.wait_for_function("() => document.getElementById('sse-status-indicator')?.dataset.sync === 'synced'")

        new_roles = [p.evaluate("() => window.SSEBridge.getMultiplexRole()") for p, _ in survivors]
        assert sorted(new_roles) == ["follower", "leader"], f"Expected 1 new leader + 1 follower, got {new_roles}"
        assert len(dispatcher._streams) == 1

        for p, zid in survivors:
            dispatcher.publish(zid, {"stage": "enrichment", "marker": f"after-failover-{zid}"})
            p.wait_for_function(
                "m => window.__failoverEvents.some(e => e.marker === m)",
                arg=f"after-failover-{zid}",
            )
    finally:
        for p in reversed(pages):
            _cleanup_page_streams(p)
            if p is not page and not p.is_closed():
                p.close()
        for zid in zids:
            subscriber_barrier.flush_closed_peers(zid, 0)


def test_multiplex_hub_isolates_credentials_and_never_broadcasts_plaintext_token(
    page, tmp_path, running_controller, subscriber_barrier
):
    """BroadcastChannel and Web Lock names must hash credentials and never leak api_token."""
    url, server, adapter = running_controller
    _configure_sqlite_world(server, adapter, tmp_path)
    zid = "20261205300001"
    _seed_session(server, adapter, zid, pending=False)

    _serve_minimal_sse_harness(page, url)
    try:
        secret = server.api_key
        captured = page.evaluate(
            """([zid, baseUrl, tok]) => {
                window.__busAudit = {channels: [], locks: [], messages: []};
                const OrigBC = window.BroadcastChannel;
                window.BroadcastChannel = function(name) {
                    window.__busAudit.channels.push(name);
                    const ch = new OrigBC(name);
                    const origPost = ch.postMessage.bind(ch);
                    ch.postMessage = function(msg) {
                        window.__busAudit.messages.push(JSON.stringify(msg));
                        return origPost(msg);
                    };
                    return ch;
                };
                const origReq = navigator.locks.request.bind(navigator.locks);
                navigator.locks.request = function(name) {
                    window.__busAudit.locks.push(name);
                    return origReq.apply(navigator.locks, arguments);
                };
                window.SSEBridge.connect(zid, baseUrl, tok);
                return true;
            }""",
            [zid, url, secret],
        )
        assert captured is True
        page.wait_for_function("document.getElementById('sse-status-indicator')?.dataset.status === 'connected'")

        # Trigger token rotation to force another hub key calculation + messages.
        rotated = "rotated-secret-999"
        server.api_key = rotated
        page.evaluate("([zid, baseUrl, tok]) => window.SSEBridge.connect(zid, baseUrl, tok)", [zid, url, rotated])
        page.wait_for_function("window.__busAudit.channels.length >= 2")

        audit = page.evaluate("() => window.__busAudit")
        assert len(set(audit["channels"])) == 2
        assert len(set(audit["locks"])) == 2
        for entry in audit["channels"] + audit["locks"] + audit["messages"]:
            assert secret not in entry
            assert rotated not in entry
    finally:
        server.api_key = TOKEN
        _cleanup_page_streams(page)
        subscriber_barrier.flush_closed_peers(zid, 0)


def test_finished_event_and_completion_translated_text_include_committed_translation():
    restored = {"sentence_translation": "Готовый перевод."}
    sentences = [{"sentence_index": 1, "sentence_destination": "Иной", "text_provenance": "live:google"}]
    assert progressive.completion_translated_text(restored, sentences) == "Готовый перевод."

    failed_restored = {"sentence_translation": "[FAILED]"}
    recovered = [{"sentence_index": 1, "sentence_destination": "Перевод из sentences.", "text_provenance": "live:google"}]
    assert progressive.completion_translated_text(failed_restored, recovered) == "Перевод из sentences."
    assert progressive.completion_translated_text({"sentence_translation": "[Error: provider timeout]"}, recovered) == "Перевод из sentences."

    only_failures = [{"sentence_index": 1, "sentence_destination": "[Translation Error: HTTP 429]"}]
    assert progressive.completion_translated_text({}, only_failures) == ""

    event = progressive.finished_event(
        {"0": {}},
        "fp-1",
        {},
        None,
        sentences=recovered,
        provenance="live:google",
        translated_text="Перевод из sentences.",
    )
    assert event["translated_text"] == "Перевод из sentences."
    assert event["translatedText"] == "Перевод из sentences."

    snapshot = progressive.CompletionSnapshot({}, ["WordSource"], [["Haus"]], {}, {}, event)
    cached = progressive.cache_projection(snapshot)
    assert cached["translatedText"] == "Перевод из sentences."


def test_single_sentence_finished_event_with_only_sentences_populates_translation_without_wiping(
    page, tmp_path, running_controller, subscriber_barrier
):
    """Single-sentence stage='finished' with only sentences must render translation instead of blanking."""
    url, server, adapter = running_controller
    _configure_sqlite_world(server, adapter, tmp_path)
    server.config.set("triggers", "run_text_translation", "manual")
    zid = "20261206010001"
    headers = ["TokenOrder", "Quotation", "WordSource", "SentenceSourceIndex", "SentenceSource", "SentenceDestination", "WordDestination", "DeskSelected"]
    rows = [["0", "Haus", "Haus", "1", "Das Haus.", "", "дом", "0"]]
    adapter.save_session(
        session_zid=zid,
        slug="single-finished-fallback",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Das Haus.",
        headers=headers,
        data_rows=rows,
        sentences=[{"session_zid": zid, "sentence_index": 1, "sentence_source": "Das Haus.", "sentence_destination": "", "sentence_destination2": "", "text_provenance": None}],
    )
    pending_html = with_translation_skeleton(
        desk.run_render_flow(
            text="Das Haus.",
            language="de",
            zid=zid,
            text_mode="single",
            config=server.config,
            resolved_paths=server.resolved_paths,
            tsv_path=zid,
            spawn_children=False,
            api_token=server.api_key,
            server_enabled=True,
        )
    )
    route_url = f"{url}/single-finished-fallback/{zid}"
    page.route(route_url, lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=pending_html))
    try:
        page.goto(route_url, wait_until="domcontentloaded")
        expect(page.locator("#translation-container .skeleton-loader[data-pending='true']")).to_have_count(1)
        page.evaluate(
            """() => window.receiveUpdate({
                type: 'update',
                stage: 'finished',
                status: 'success',
                rows: {},
                sentences: [{ sentence_index: 1, sentence_destination: 'Перевод предложения.', text_provenance: 'live:google' }],
                text_provenance: 'live:google'
            })"""
        )
        expect(page.locator("#translation-container")).to_have_text("Перевод предложения.")
        expect(page.locator("#translation-container .skeleton-loader")).to_have_count(0)
        expect(page.locator("#translation-container [data-pending='true']")).to_have_count(0)
        expect(page.locator("#translation-container")).to_have_attribute("data-provenance", "live:google")
    finally:
        _cleanup_page_streams(page)
        subscriber_barrier.flush_closed_peers(zid, 0)


def test_follower_tab_recovers_translation_committed_during_multiplex_join_gap(
    page, tmp_path, running_controller, subscriber_barrier
):
    """Follower joining an existing leader recovers committed SQLite translation missed during subscription gap."""
    url, server, adapter = running_controller
    _configure_sqlite_world(server, adapter, tmp_path)
    server.config.set("triggers", "run_text_translation", "manual")

    z_leader = "20261206020001"
    z_follower = "20261206020002"
    _seed_session(server, adapter, z_leader, pending=False)

    headers = ["TokenOrder", "Quotation", "WordSource", "SentenceSourceIndex", "SentenceSource", "SentenceDestination", "WordDestination", "DeskSelected"]
    rows = [["0", "Haus", "Haus", "1", "Das Haus.", "", "дом", "0"]]
    adapter.save_session(
        session_zid=z_follower,
        slug="follower-join-gap",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Das Haus.",
        headers=headers,
        data_rows=rows,
        sentences=[{"session_zid": z_follower, "sentence_index": 1, "sentence_source": "Das Haus.", "sentence_destination": "", "sentence_destination2": "", "text_provenance": None}],
    )
    pending_follower_html = with_translation_skeleton(
        desk.run_render_flow(
            text="Das Haus.",
            language="de",
            zid=z_follower,
            text_mode="single",
            config=server.config,
            resolved_paths=server.resolved_paths,
            tsv_path=z_follower,
            spawn_children=False,
            api_token=server.api_key,
            server_enabled=True,
        )
    )

    # Simulate translation + worker completion committing to SQLite during follower's multiplex join gap.
    adapter.save_session(
        session_zid=z_follower,
        slug="follower-join-gap",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Das Haus.",
        headers=headers,
        data_rows=[["0", "Haus", "Haus", "1", "Das Haus.", "Перевод через фолловера.", "дом", "0"]],
        sentences=[{"session_zid": z_follower, "sentence_index": 1, "sentence_source": "Das Haus.", "sentence_destination": "Перевод через фолловера.", "sentence_destination2": "Перевод через фолловера.", "text_provenance": "live:google"}],
    )
    adapter.db.set_worker_status(z_follower, "finished", finished_at="2026-12-06T07:35:00+00:00")
    server.arbiter.sessions[z_follower] = {
        "session_zid": z_follower,
        "language": "de",
        "headers": list(headers),
        "data_rows": [["0", "Haus", "Haus", "1", "Das Haus.", "", "дом", "0"]],
        "translatedText": "",
        "lock": threading.Lock(),
    }

    tab2 = page.context.new_page()
    sse_http_requests = []
    committed_status_requests = []
    page.context.on("request", lambda req: sse_http_requests.append(req.url) if "/api/v1/events?" in req.url else None)
    tab2.on("request", lambda req: committed_status_requests.append(req.url) if "/session/status" in req.url and "committed=1" in req.url else None)

    follower_url = f"{url}/follower-pending/{z_follower}"
    tab2.route(follower_url, lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=pending_follower_html))
    try:
        page.set_default_timeout(8000)
        tab2.set_default_timeout(8000)
        page.goto(f"{url}/?session_zid={z_leader}&seq_num=1", wait_until="domcontentloaded")
        page.wait_for_function("() => document.getElementById('sse-status-indicator')?.dataset.sync === 'synced'")
        assert page.evaluate("() => window.SSEBridge.getMultiplexRole()") == "leader"

        tab2.goto(follower_url, wait_until="domcontentloaded")
        tab2.wait_for_function("() => document.getElementById('sse-status-indicator')?.dataset.sync === 'synced'")
        assert tab2.evaluate("() => window.SSEBridge.getMultiplexRole()") == "follower"
        assert len(sse_http_requests) == 1, f"Expected 1 SSE GET across leader + follower, got {sse_http_requests}"
        assert len(committed_status_requests) >= 1
        assert tab2.evaluate("() => window.SSEBridge.needsCommittedRecovery()") is False

        expect(tab2.locator("#translation-container")).to_have_text("Перевод через фолловера.")
        expect(tab2.locator("#translation-container .skeleton-loader")).to_have_count(0)
        expect(tab2.locator("#translation-container")).to_have_attribute("data-provenance", "live:google")
    finally:
        for p in (tab2, page):
            _cleanup_page_streams(p)
            if p is not page and not p.is_closed():
                p.close()
        for z in (z_leader, z_follower):
            subscriber_barrier.flush_closed_peers(z, 0)
