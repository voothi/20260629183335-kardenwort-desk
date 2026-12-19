"""E2E-12 (UC-12): Admin sessions library, project linking/reordering, Trash restore/purge, and fail-closed auth."""
from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import E2EWorld


@pytest.mark.smoke
def test_e2e_12_smoke_admin_sessions_project_link_reorder_and_trash(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """UC-12 golden path: create project, link/reorder sessions, soft-delete/restore/purge in Trash."""
    zid1 = e2e_world.seed_two_sentence_session("20261215061201")
    zid2 = e2e_world.seed_two_sentence_session("20261215061202")

    e2e_page.goto(e2e_world.admin_url(), wait_until="domcontentloaded")
    expect(e2e_page.get_by_test_id("admin-nav")).to_be_visible()

    # 1. Create a root project node.
    e2e_page.get_by_test_id("admin-new-root-project").click()
    expect(e2e_page.get_by_test_id("admin-project-modal")).to_be_visible()
    e2e_page.get_by_test_id("admin-project-title-input").fill("Book One")
    with e2e_page.expect_response(lambda r: "/api/v1/admin/projects" in r.url and r.status == 200):
        e2e_page.get_by_test_id("admin-project-save").click()
    project_node = e2e_page.get_by_test_id("admin-project-node").first
    expect(project_node).to_contain_text("Book One")
    project_id = project_node.get_attribute("data-id")
    assert project_id

    # 2. Switch to Sessions Library and link both sessions to Book One.
    e2e_page.get_by_test_id("admin-tab-sessions").click()
    expect(e2e_page.get_by_test_id("admin-session-row")).to_have_count(2)

    for target_zid in (zid1, zid2):
        row = e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{target_zid}"]')
        row.get_by_test_id("admin-session-assign").click()
        expect(e2e_page.get_by_test_id("admin-assign-modal")).to_be_visible()
        e2e_page.get_by_test_id("admin-assign-select").select_option(project_id)
        with e2e_page.expect_response(lambda r: "/api/v1/admin/projects/link" in r.url and r.status == 200):
            e2e_page.get_by_test_id("admin-assign-save").click()

    # 3. Switch back to Project Tree and reorder linked sessions cleanly.
    e2e_page.get_by_test_id("admin-tab-tree").click()
    linked = e2e_page.get_by_test_id("admin-linked-session")
    expect(linked).to_have_count(2)
    initial_order = [linked.nth(0).get_attribute("data-zid"), linked.nth(1).get_attribute("data-zid")]
    with e2e_page.expect_response(lambda r: "/api/v1/admin/projects/reorder" in r.url and r.status == 200):
        linked.nth(1).get_by_test_id("admin-session-move-up").click()
    expect(linked.nth(0)).to_have_attribute("data-zid", initial_order[1])

    # 4. Soft-delete zid2, restore from Trash, soft-delete again, and permanently purge.
    e2e_page.get_by_test_id("admin-tab-sessions").click()
    row2 = e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{zid2}"]')
    row2.get_by_test_id("admin-session-delete").click()
    expect(e2e_page.get_by_test_id("admin-confirm-modal")).to_be_visible()
    with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions/delete" in r.url and r.status == 200):
        e2e_page.get_by_test_id("admin-confirm-ok").click()
    expect(e2e_page.get_by_test_id("admin-session-row")).to_have_count(1)

    e2e_page.get_by_test_id("admin-tab-trash").click()
    trash_item = e2e_page.locator(f'[data-testid="admin-trash-item"][data-trash-id="{zid2}"]')
    expect(trash_item).to_be_visible()
    with e2e_page.expect_response(lambda r: "/api/v1/admin/trash/restore" in r.url and r.status == 200):
        trash_item.get_by_test_id("admin-trash-restore").click()
    expect(trash_item).to_have_count(0)
    assert e2e_world.adapter.db.get_session(zid2) is not None

    e2e_page.get_by_test_id("admin-tab-sessions").click()
    row2 = e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{zid2}"]')
    row2.get_by_test_id("admin-session-delete").click()
    with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions/delete" in r.url and r.status == 200):
        e2e_page.get_by_test_id("admin-confirm-ok").click()

    e2e_page.get_by_test_id("admin-tab-trash").click()
    expect(e2e_page.locator(f'[data-testid="admin-trash-item"][data-trash-id="{zid2}"]')).to_be_visible()
    e2e_page.get_by_test_id("admin-purge-trash").click()
    expect(e2e_page.get_by_test_id("admin-confirm-modal")).to_be_visible()
    with e2e_page.expect_response(lambda r: "/api/v1/admin/trash/purge" in r.url and r.status == 200):
        e2e_page.get_by_test_id("admin-confirm-ok").click()
    expect(e2e_page.locator(f'[data-testid="admin-trash-item"][data-trash-id="{zid2}"]')).to_have_count(0)
    assert e2e_world.adapter.db.get_session(zid2) is None


def test_e2e_12_fail_closed_auth_and_dismissible_toast_recovery(
    e2e_world: E2EWorld,
    e2e_unauth_page,
) -> None:
    """Admin API fails closed without valid token, surfaces dismissible error toast, and recovers cleanly."""
    zid = e2e_world.seed_two_sentence_session("20261215061203")

    # Direct API call with missing or wrong token fails closed (401/403).
    status_missing, _ = e2e_world.api_request("GET", "/api/v1/admin/sessions", token="")
    status_wrong, _ = e2e_world.api_request("GET", "/api/v1/admin/sessions", token="wrong-token")
    assert status_missing == 403, status_missing
    assert status_wrong == 403, status_wrong

    e2e_unauth_page.goto(e2e_world.admin_url(), wait_until="domcontentloaded")
    # Set invalid token in Admin UI -> protected sessions fetch fails closed with dismissible error toast.
    e2e_unauth_page.get_by_test_id("admin-token-input").fill("invalid-admin-token")
    with e2e_unauth_page.expect_response(
        lambda r: "/api/v1/admin/" in r.url and r.status == 403
    ):
        e2e_unauth_page.get_by_test_id("admin-save-token-btn").click()

    err_toast = e2e_unauth_page.locator('[data-testid="admin-toast"][role="alert"]').first
    expect(err_toast).to_be_visible()
    err_toast.click()
    expect(err_toast).to_have_count(0)

    # Entering valid token recovers full authenticated access without leaking token into URL.
    e2e_unauth_page.get_by_test_id("admin-token-input").fill(e2e_world.token)
    e2e_unauth_page.get_by_test_id("admin-save-token-btn").click()

    with e2e_unauth_page.expect_response(
        lambda r: "/api/v1/admin/sessions" in r.url and r.status == 200
    ):
        e2e_unauth_page.get_by_test_id("admin-tab-sessions").click()

    expect(
        e2e_unauth_page.locator(f'[data-testid="admin-session-row"][data-zid="{zid}"]')
    ).to_be_visible()
    assert e2e_world.token not in e2e_unauth_page.url
    assert e2e_unauth_page.evaluate("() => localStorage.getItem('kardenwort_api_token')") is None
    assert e2e_unauth_page.evaluate(
        "() => Object.keys(localStorage).filter((k) => /token|api_key/i.test(k))"
    ) == []

    # Pre-seeding localStorage must NOT hydrate window.state.token when bootstrap token is empty.
    raw_admin_html = e2e_unauth_page.content()
    empty_boot_html = re.sub(
        r'<script id="kardenwort-admin-bootstrap" type="application/json">.*?</script>',
        '<script id="kardenwort-admin-bootstrap" type="application/json">{"api_token": ""}</script>',
        raw_admin_html,
        count=1,
        flags=re.DOTALL,
    )
    assert empty_boot_html != raw_admin_html
    e2e_unauth_page.evaluate(
        "(tok) => localStorage.setItem('kardenwort_api_token', tok)",
        e2e_world.token,
    )

    def _is_admin_url(url: str) -> bool:
        return url.split("?", 1)[0].rstrip("/").endswith("/admin")

    e2e_unauth_page.route(
        _is_admin_url,
        lambda route: route.fulfill(status=200, content_type="text/html; charset=utf-8", body=empty_boot_html),
    )
    try:
        e2e_unauth_page.goto(e2e_world.admin_url(), wait_until="domcontentloaded")
        assert e2e_unauth_page.evaluate("() => window.state.token") == ""
    finally:
        e2e_unauth_page.unroute(_is_admin_url)
        e2e_unauth_page.evaluate("() => localStorage.removeItem('kardenwort_api_token')")


def test_e2e_12_admin_aria_attributes_and_malformed_bootstrap_fail_fast(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.5 Phase 3: Admin nav tabs track aria-selected, link modal has aria-labelledby, bad bootstrap throws."""
    e2e_page.goto(e2e_world.admin_url(), wait_until="domcontentloaded")
    expect(e2e_page.get_by_test_id("admin-nav")).to_be_visible()

    # Initial aria-selected state across all 5 nav tabs
    expect(e2e_page.get_by_test_id("admin-tab-tree")).to_have_attribute("aria-selected", "true")
    for inactive_id in (
        "admin-tab-sessions",
        "admin-tab-trash",
        "admin-tab-maintenance",
        "admin-tab-telemetry",
    ):
        expect(e2e_page.get_by_test_id(inactive_id)).to_have_attribute("aria-selected", "false")

    # Switching tab updates aria-selected dynamically
    e2e_page.get_by_test_id("admin-tab-sessions").click()
    expect(e2e_page.get_by_test_id("admin-tab-sessions")).to_have_attribute("aria-selected", "true")
    expect(e2e_page.get_by_test_id("admin-tab-tree")).to_have_attribute("aria-selected", "false")

    # Link session modal links aria-labelledby to #link-modal-title
    expect(e2e_page.get_by_test_id("admin-link-modal")).to_have_attribute(
        "aria-labelledby", "link-modal-title"
    )
    expect(e2e_page.locator("#link-modal-title")).to_have_text("Link Session")

    # Malformed #kardenwort-admin-bootstrap fails fast instead of swallowing at console.debug
    raw_admin = e2e_page.content()
    bad_admin = re.sub(
        r'<script id="kardenwort-admin-bootstrap" type="application/json">.*?</script>',
        '<script id="kardenwort-admin-bootstrap" type="application/json">{bad json</script>',
        raw_admin,
        count=1,
        flags=re.DOTALL,
    )
    assert bad_admin != raw_admin
    tmp_page = e2e_page.context.new_page()
    try:
        errors: list[str] = []
        tmp_page.on("pageerror", lambda err: errors.append(str(err)))
        tmp_page.route(
            lambda url: url.split("?", 1)[0].rstrip("/").endswith("/admin"),
            lambda route: route.fulfill(status=200, content_type="text/html; charset=utf-8", body=bad_admin),
        )
        tmp_page.goto(e2e_world.admin_url(), wait_until="load")
        assert any("Malformed #kardenwort-admin-bootstrap JSON" in msg for msg in errors), errors
    finally:
        tmp_page.close()


def test_e2e_12_batch_scope_normalization_confirmation_pagination_rejection_and_cache_invalidation(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.14 Task 1.2: Admin UI batch scope normalization, ordering, rejection preservation, and cache fences."""
    import json
    from kardenwort_db import KardenwortDB

    db = e2e_world.adapter.db
    proj_id = db.create_project(title="Batch UI Target", slug="batch-ui-target")
    zids = [
        e2e_world.seed_two_sentence_session("20261219202101", language="de"),
        e2e_world.seed_two_sentence_session("20261219202102", language="de"),
        e2e_world.seed_two_sentence_session("20261219202103", language="fr"),
    ]
    for z in zids:
        e2e_world.server.arbiter.sessions[z] = {"zid": z}
        with e2e_world.server.arbiter.enrichment_queue._lock:
            e2e_world.server.arbiter.enrichment_queue._progressive_generations[z] = 1

    e2e_page.goto(e2e_world.admin_url(), wait_until="domcontentloaded")
    e2e_page.get_by_test_id("admin-tab-sessions").click()
    expect(e2e_page.get_by_test_id("admin-session-row")).to_have_count(3)

    # 1. Explicit batch-link preserves table order and sends strict explicit payload (no filter/all_matching keys)
    row_order = [
        e2e_page.get_by_test_id("admin-session-row").nth(i).get_attribute("data-zid")
        for i in range(3)
    ]
    captured_link_bodies: list[dict] = []

    def _observe_link(route):
        if "/api/v1/admin/projects/batch-link" in route.request.url:
            captured_link_bodies.append(json.loads(route.request.post_data or "{}"))
        route.continue_()

    e2e_page.route("**/api/v1/admin/projects/batch-link", _observe_link)
    try:
        e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{row_order[0]}"] .session-row-checkbox').click()
        e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{row_order[2]}"] .session-row-checkbox').click()
        e2e_page.get_by_test_id("admin-batch-assign").click()
        expect(e2e_page.get_by_test_id("admin-assign-modal")).to_be_visible()
        e2e_page.get_by_test_id("admin-assign-select").select_option(str(proj_id))
        with e2e_page.expect_response(lambda r: "/api/v1/admin/projects/batch-link" in r.url and r.status == 200):
            e2e_page.get_by_test_id("admin-assign-save").click()
    finally:
        e2e_page.unroute("**/api/v1/admin/projects/batch-link", _observe_link)

    assert len(captured_link_bodies) == 1
    assert captured_link_bodies[0] == {
        "project_id": proj_id,
        "mode": "explicit",
        "session_zids": [row_order[0], row_order[2]],
    }
    ro_db = KardenwortDB(db_path=e2e_world.db_path, read_only=True)
    assert [r["session_zid"] for r in ro_db.get_project_sessions(proj_id)] == [row_order[0], row_order[2]]

    # 2. Server rejection keeps current selection and filter without retrying with a wider scope
    rejected_attempts = 0

    def _reject_delete(route):
        nonlocal rejected_attempts
        rejected_attempts += 1
        route.fulfill(
            status=400,
            content_type="application/json",
            body=json.dumps({"error_code": "INVALID_PAYLOAD", "message": "Rejected test scope"}),
        )

    e2e_page.route("**/api/v1/admin/sessions/batch-delete", _reject_delete)
    try:
        e2e_page.get_by_test_id("admin-batch-delete").click()
        expect(e2e_page.get_by_test_id("admin-confirm-modal")).to_be_visible()
        expect(e2e_page.get_by_test_id("admin-confirm-message")).to_contain_text("2 session(s)")
        with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions/batch-delete" in r.url and r.status == 400):
            e2e_page.get_by_test_id("admin-confirm-ok").click()
        expect(e2e_page.locator('[data-testid="admin-toast"][role="alert"]').first).to_be_visible()
    finally:
        e2e_page.unroute("**/api/v1/admin/sessions/batch-delete", _reject_delete)

    assert rejected_attempts == 1
    assert e2e_page.evaluate("() => window.state.sessionsExplorer.selectedZids.size") == 2
    assert e2e_page.evaluate("() => window.state.sessionsExplorer.allMatching") is False

    # 2b. Late list response for a prior filter cannot replace a newer filter or alter its rows
    e2e_page.evaluate(
        """() => {
            const origFetch = window.fetch.bind(window);
            window.__origFetch = origFetch;
            window.__staleFetchRelease = null;
            window.fetch = (url, opts) => {
                if (typeof url === 'string' && url.includes('language=fr')) {
                    return new Promise((resolve) => {
                        window.__staleFetchRelease = () => {
                            resolve(new Response(JSON.stringify({
                                status: 'success',
                                data: {
                                    ok: true,
                                    sessions: [{
                                        zid: '20261219202103',
                                        slug: 'stale-fr',
                                        source_language: 'fr',
                                        projects: [],
                                    }],
                                    total_count: 1,
                                }
                            }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
                        };
                    });
                }
                return origFetch(url, opts);
            };
        }"""
    )
    try:
        e2e_page.get_by_test_id("admin-sessions-lang-filter").select_option("fr")
        with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions?" in r.url and "language=de" in r.url):
            e2e_page.get_by_test_id("admin-sessions-lang-filter").select_option("de")
        expect(e2e_page.get_by_test_id("admin-session-row")).to_have_count(2)
        e2e_page.evaluate("() => { if (window.__staleFetchRelease) window.__staleFetchRelease(); }")
        # Trigger a microtask flush and confirm stale fr payload did not replace the newer de filter
        lang_now = e2e_page.evaluate(
            "async () => { await Promise.resolve(); return window.state.sessionsExplorer.language; }"
        )
        assert lang_now == "de"
        expect(e2e_page.get_by_test_id("admin-session-row")).to_have_count(2)
    finally:
        e2e_page.evaluate(
            "() => { if (window.__origFetch) { window.fetch = window.__origFetch; delete window.__origFetch; } }"
        )
    with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions?" in r.url and "language=" not in r.url):
        e2e_page.get_by_test_id("admin-sessions-lang-filter").select_option("")

    # 3. Cross-page all_matching batch-delete with normalized empty filter {} and exclusion
    # Also verify all-excluded global batch-delete has zero effects before deleting 2 of 3 sessions
    st_all_ex, body_all_ex = e2e_world.api_request(
        "POST",
        "/api/v1/admin/sessions/batch-delete",
        body={"mode": "all_matching", "filter": {}, "excluded_zids": list(zids)},
    )
    assert st_all_ex == 200 and body_all_ex["data"]["deleted_count"] == 0
    assert ro_db.search_sessions()[1] == 3

    e2e_page.evaluate(
        """() => {
            window.state.sessionsExplorer.pageSize = 2;
            window.state.sessionsExplorer.page = 1;
            window.state.sessionsExplorer.language = 'all';
            window.clearAllSelections();
        }"""
    )
    with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions?" in r.url and r.status == 200):
        e2e_page.evaluate("() => window.loadSessionsExplorer(true)")
    expect(e2e_page.get_by_test_id("admin-session-row")).to_have_count(2)
    e2e_page.get_by_test_id("admin-master-checkbox").click()
    e2e_page.locator("#btn-select-all-matching").click()
    # Exclude first row on page 1 so 2 of 3 sessions are deleted; verify pagination moves to page 2 cleanly
    excluded_zid = e2e_page.get_by_test_id("admin-session-row").nth(0).get_attribute("data-zid")
    e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{excluded_zid}"] .session-row-checkbox').click()
    with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions?" in r.url and r.status == 200):
        e2e_page.get_by_test_id("admin-sessions-next").click()
    expect(e2e_page.get_by_test_id("admin-session-row")).to_have_count(1)
    expect(e2e_page.locator("#sessions-selected-count")).to_have_text("2 selected")

    captured_del_bodies: list[dict] = []

    def _observe_delete(route):
        captured_del_bodies.append(json.loads(route.request.post_data or "{}"))
        route.continue_()

    e2e_page.route("**/api/v1/admin/sessions/batch-delete", _observe_delete)
    try:
        e2e_page.get_by_test_id("admin-batch-delete").click()
        expect(e2e_page.get_by_test_id("admin-confirm-modal")).to_be_visible()
        expect(e2e_page.get_by_test_id("admin-confirm-message")).to_contain_text("2 session(s)")
        with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions/batch-delete" in r.url and r.status == 200):
            e2e_page.get_by_test_id("admin-confirm-ok").click()
    finally:
        e2e_page.unroute("**/api/v1/admin/sessions/batch-delete", _observe_delete)

    assert len(captured_del_bodies) == 1
    assert captured_del_bodies[0] == {
        "mode": "all_matching",
        "filter": {},
        "excluded_zids": [excluded_zid],
    }
    expect(e2e_page.get_by_test_id("admin-session-row")).to_have_count(1)
    assert ro_db.get_session(excluded_zid) is not None
    assert excluded_zid in e2e_world.server.arbiter.sessions
    for deleted_z in [z for z in zids if z != excluded_zid]:
        assert ro_db.get_session(deleted_z) is None
        assert deleted_z not in e2e_world.server.arbiter.sessions
        with e2e_world.server.arbiter.enrichment_queue._lock:
            assert e2e_world.server.arbiter.enrichment_queue._progressive_generations[deleted_z] == 2


def test_e2e_12_f7_active_assignment_badges_dropdown_filters_and_trash_restore_parity(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.14 Task 1.3: Active assignment parity across badges, dropdown, filters, cross-page selection, Trash."""
    from kardenwort_db import KardenwortDB

    db = e2e_world.adapter.db
    p_trash = db.create_project(title="Trashable Node", slug="trashable-node")
    p_live_1 = db.create_project(title="Live Alpha", slug="live-alpha")
    p_live_2 = db.create_project(title="Live Beta", slug="live-beta")

    s_unassigned = e2e_world.seed_two_sentence_session("20261219202301")
    s_trashed_only = e2e_world.seed_two_sentence_session("20261219202302")
    s_mixed = e2e_world.seed_two_sentence_session("20261219202303")
    s_live_only = e2e_world.seed_two_sentence_session("20261219202304")

    assert db.link_session_to_project(p_trash, s_trashed_only) is True
    assert db.link_session_to_project(p_live_1, s_mixed) is True
    assert db.link_session_to_project(p_live_2, s_mixed) is True
    assert db.link_session_to_project(p_trash, s_mixed) is True
    assert db.link_session_to_project(p_live_1, s_live_only) is True
    assert db.soft_delete_project(p_trash) is True

    e2e_page.goto(e2e_world.admin_url(), wait_until="domcontentloaded")
    e2e_page.get_by_test_id("admin-tab-sessions").click()
    expect(e2e_page.get_by_test_id("admin-session-row")).to_have_count(4)

    # 1. Badges reflect ONLY active projects (trashed-only has 0 badges; mixed has exactly 2 badges)
    trashed_only_row = e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{s_trashed_only}"]')
    mixed_row = e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{s_mixed}"]')
    expect(trashed_only_row.locator(".project-tag")).to_have_count(0)
    expect(mixed_row.locator(".project-tag")).to_have_count(2)

    # 2. Master dropdown Assigned / Unassigned agrees with active assignment rules
    e2e_page.locator("#btn-master-dropdown-toggle").click()
    e2e_page.locator('#master-dropdown-menu .dropdown-item[data-select="assigned"]').click()
    selected_assigned = sorted(e2e_page.evaluate("() => Array.from(window.state.sessionsExplorer.selectedZids)"))
    assert selected_assigned == sorted([s_mixed, s_live_only])

    e2e_page.locator("#btn-master-dropdown-toggle").click()
    e2e_page.locator('#master-dropdown-menu .dropdown-item[data-select="unassigned"]').click()
    selected_unassigned = sorted(e2e_page.evaluate("() => Array.from(window.state.sessionsExplorer.selectedZids)"))
    assert selected_unassigned == sorted([s_unassigned, s_trashed_only])

    # 3. Assigned and Unassigned filter dropdowns match totals, rows, and zero duplicates
    with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions?" in r.url and "assigned=assigned" in r.url):
        e2e_page.get_by_test_id("admin-sessions-assign-filter").select_option("assigned")
    expect(e2e_page.get_by_test_id("admin-session-row")).to_have_count(2)
    expect(e2e_page.locator("#sessions-total-info")).to_have_text("Total: 2 sessions")

    with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions?" in r.url and "assigned=unassigned" in r.url):
        e2e_page.get_by_test_id("admin-sessions-assign-filter").select_option("unassigned")
    expect(e2e_page.get_by_test_id("admin-session-row")).to_have_count(2)
    expect(e2e_page.locator("#sessions-total-info")).to_have_text("Total: 2 sessions")

    # 4. Restore trashed project via Trash UI -> badge, filter totals, and SQLite readback all converge
    e2e_page.get_by_test_id("admin-tab-trash").click()
    trash_proj = e2e_page.locator(f'[data-testid="admin-trash-item"][data-trash-id="{p_trash}"]')
    expect(trash_proj).to_be_visible()
    with e2e_page.expect_response(lambda r: "/api/v1/admin/trash/restore" in r.url and r.status == 200):
        trash_proj.get_by_test_id("admin-trash-restore").click()

    e2e_page.get_by_test_id("admin-tab-sessions").click()
    with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions?" in r.url and "assigned=assigned" in r.url):
        e2e_page.get_by_test_id("admin-sessions-assign-filter").select_option("assigned")
    expect(e2e_page.get_by_test_id("admin-session-row")).to_have_count(3)
    expect(trashed_only_row.locator(".project-tag")).to_have_count(1)
    expect(mixed_row.locator(".project-tag")).to_have_count(3)

    ro_db = KardenwortDB(db_path=e2e_world.db_path, read_only=True)
    asgn_rows, asgn_total = ro_db.search_sessions(assigned="assigned")
    assert asgn_total == 3 and {r["zid"] for r in asgn_rows} == {s_trashed_only, s_mixed, s_live_only}


def test_e2e_12_f3_f8_mixed_browser_drop_strict_utf8_and_collision_protection(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.14 Task 3.3: Mixed browser drop distinguishes valid, 409 active/trashed collisions, and bad UTF-8."""
    import json
    from kardenwort_db import KardenwortDB

    db = e2e_world.adapter.db
    proj_id = db.create_project(title="Keep Linked", slug="keep-linked")
    z_active = e2e_world.seed_two_sentence_session("20261219221201", language="de")
    z_trashed = e2e_world.seed_two_sentence_session("20261219221202", language="de")
    assert db.link_session_to_project(proj_id, z_active) is True
    assert db.soft_delete_session(z_trashed) is True

    ro_db = KardenwortDB(db_path=e2e_world.db_path, read_only=True)
    active_before = ro_db.get_session_bundle(z_active)
    with ro_db.get_connection(read_only=True) as conn:
        trashed_before = dict(conn.execute("SELECT * FROM sessions WHERE zid = ?;", (z_trashed,)).fetchone())

    e2e_page.goto(e2e_world.admin_url(), wait_until="domcontentloaded")
    e2e_page.get_by_test_id("admin-tab-sessions").click()
    expect(e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{z_active}"]')).to_be_visible()

    z_new = "20261219221203"
    valid_multiline_tsv = (
        "\ufeff# drop-metadata\n"
        "TokenOrder\tSentenceSourceIndex\tSentenceSource\tSentenceDestination\t"
        "Quotation\tWordSource\tWordDestination\tDeskSelected\n"
        '0\t1\t"Zeile 1\n# literal\nZeile 2"\t"Строка 1\nСтрока 2"\tZeile\tZeile\tстрока\t1\n'
    )
    collision_tsv = (
        "TokenOrder\tSentenceSourceIndex\tSentenceSource\tQuotation\tWordSource\tWordDestination\n"
        "0\t1\tAttempted overwrite.\tHaus\tHaus\tdom\n"
    )

    observed_uploads: list[tuple[str, int]] = []

    def _on_response(resp) -> None:
        if "/api/v1/sessions/import-tsv" in resp.url and resp.request.method == "POST":
            payload = json.loads(resp.request.post_data or "{}")
            observed_uploads.append((str(payload.get("filename") or ""), resp.status))

    e2e_page.on("response", _on_response)
    try:
        # Dispatch real browser drop event with 4 mixed files:
        # 1) valid multiline new TSV, 2) active collision, 3) trashed collision, 4) malformed UTF-8 bytes
        e2e_page.evaluate(
            """(spec) => {
                const dt = new DataTransfer();
                for (const item of spec) {
                    const bytes = new Uint8Array(item.bytes);
                    const file = new File([bytes], item.name, { type: 'text/tab-separated-values' });
                    dt.items.add(file);
                }
                const zone = document.getElementById('sessions-drop-zone');
                const evt = new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dt });
                zone.dispatchEvent(evt);
            }""",
            [
                {"name": f"{z_new}-fresh.de.tsv", "bytes": list(valid_multiline_tsv.encode("utf-8"))},
                {"name": f"{z_active}-active-collision.de.tsv", "bytes": list(collision_tsv.encode("utf-8"))},
                {"name": f"{z_trashed}-trashed-collision.de.tsv", "bytes": list(collision_tsv.encode("utf-8"))},
                {"name": "20261219221204-bad-utf8.de.tsv", "bytes": [0x57, 0x6F, 0x72, 0x64, 0xFF, 0xFE, 0x80]},
            ],
        )

        # Wait for all 4 per-file results AND the newly imported session row without page reload
        results_loc = e2e_page.get_by_test_id("admin-import-result")
        expect(results_loc).to_have_count(4)
        expect(e2e_page.get_by_test_id("admin-import-summary")).to_contain_text(
            "1 succeeded, 3 failed (2 conflict(s), 1 error(s))"
        )
        expect(
            e2e_page.locator(f'[data-testid="admin-import-result"][data-filename="{z_new}-fresh.de.tsv"]')
        ).to_have_attribute("data-outcome", "imported")
        expect(
            e2e_page.locator(f'[data-testid="admin-import-result"][data-filename="{z_active}-active-collision.de.tsv"]')
        ).to_have_attribute("data-outcome", "conflict")
        expect(
            e2e_page.locator(
                f'[data-testid="admin-import-result"][data-filename="{z_trashed}-trashed-collision.de.tsv"]'
            )
        ).to_have_attribute("data-outcome", "conflict")
        expect(
            e2e_page.locator('[data-testid="admin-import-result"][data-filename="20261219221204-bad-utf8.de.tsv"]')
        ).to_have_attribute("data-outcome", "error")

        # Newly imported session appears live in Sessions Library without reload
        expect(e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{z_new}"]')).to_be_visible()
        expect(e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{z_trashed}"]')).to_have_count(0)
    finally:
        e2e_page.remove_listener("response", _on_response)

    # Exactly 3 HTTP POSTs (bad UTF-8 rejected in browser before network; zero implicit retries)
    assert observed_uploads == [
        (f"{z_new}-fresh.de.tsv", 200),
        (f"{z_active}-active-collision.de.tsv", 409),
        (f"{z_trashed}-trashed-collision.de.tsv", 409),
    ]

    # Independent SQLite verification: new session preserved multiline text; active & trashed untouched
    new_bundle = ro_db.get_session_bundle(z_new)
    assert new_bundle is not None
    assert new_bundle["sentences"][0]["sentence_source"] == "Zeile 1\n# literal\nZeile 2"
    assert new_bundle["sentences"][0]["sentence_destination"] == "Строка 1\nСтрока 2"
    assert ro_db.get_session_bundle(z_active) == active_before
    assert [r["session_zid"] for r in ro_db.get_project_sessions(proj_id)] == [z_active]
    with ro_db.get_connection(read_only=True) as conn:
        trashed_after = dict(conn.execute("SELECT * FROM sessions WHERE zid = ?;", (z_trashed,)).fetchone())
    assert trashed_after == trashed_before
    assert ro_db.get_session_bundle("20261219221204") is None
