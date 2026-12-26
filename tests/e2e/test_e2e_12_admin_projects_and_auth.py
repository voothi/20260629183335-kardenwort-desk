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


def _seed_bulk_sessions(db, items: list[tuple[str, str, str]]) -> None:
    """Seed many minimal active sessions in one transaction for bulk F1 admin tests."""
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).isoformat()
    with db.get_connection() as conn:
        for idx, (zid, slug, lang) in enumerate(items):
            ts = f"2026-12-20T00:{idx // 60:02d}:{idx % 60:02d}+00:00"
            conn.execute(
                """
                INSERT INTO sessions
                    (zid, slug, source_language, target_language, text_mode, source_raw_text, created_at, updated_at)
                VALUES (?, ?, ?, 'ru', 'single', ?, ?, ?);
                """,
                (zid, slug, lang, f"Sample {slug}.", ts, now),
            )
            conn.execute(
                "INSERT INTO sentences (session_zid, sentence_index, sentence_source) VALUES (?, 1, ?);",
                (zid, f"Sample {slug}."),
            )
            conn.execute(
                """
                INSERT INTO words (session_zid, sentence_index, token_order, quotation, lemma, selected)
                VALUES (?, 1, 0, 'Sample', 'Sample', 1);
                """,
                (zid,),
            )


def _snapshot_explorer_db_state(db_path, keep_project_id: int, target_project_id: int) -> dict:
    from kardenwort_db import KardenwortDB

    ro_db = KardenwortDB(db_path=db_path, read_only=True)
    with ro_db.get_connection(read_only=True) as conn:
        active_rows = conn.execute(
            "SELECT zid, source_language FROM sessions WHERE deleted_at IS NULL ORDER BY zid ASC;"
        ).fetchall()
        selected_rows = conn.execute(
            "SELECT session_zid, COUNT(*) AS cnt FROM words "
            "WHERE selected = 1 GROUP BY session_zid ORDER BY session_zid ASC;"
        ).fetchall()
    return {
        "active": [(str(r["zid"]), str(r["source_language"])) for r in active_rows],
        "selected": [(str(r["session_zid"]), int(r["cnt"])) for r in selected_rows],
        "keep_links": [r["session_zid"] for r in ro_db.get_project_sessions(keep_project_id)],
        "target_links": [r["session_zid"] for r in ro_db.get_project_sessions(target_project_id)],
    }


def _assert_f1_controls_fenced(e2e_page) -> None:
    expect(e2e_page.locator("#sessions-selection-banner")).to_be_hidden()
    expect(e2e_page.get_by_test_id("admin-batch-toolbar")).to_be_hidden()
    expect(e2e_page.get_by_test_id("admin-master-checkbox")).to_be_disabled()
    expect(e2e_page.get_by_test_id("admin-master-checkbox")).to_have_attribute("aria-disabled", "true")
    expect(e2e_page.locator("#btn-master-dropdown-toggle")).to_be_disabled()
    expect(e2e_page.locator("#btn-master-dropdown-toggle")).to_have_attribute("aria-disabled", "true")


def _attempt_fenced_batch_gestures(e2e_page) -> None:
    e2e_page.evaluate(
        """() => {
            const ids = ['btn-select-all-matching', 'btn-batch-delete-sessions', 'btn-batch-assign-sessions'];
            for (const id of ids) {
                const el = document.getElementById(id);
                if (!el) continue;
                el.click();
                el.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
                el.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true, cancelable: true }));
            }
            if (typeof window.deleteBatchSelectedSessions === 'function') {
                void window.deleteBatchSelectedSessions();
            }
            if (typeof window.openBatchAssignProjectModal === 'function') {
                void window.openBatchAssignProjectModal();
            }
        }"""
    )
    e2e_page.keyboard.press("Enter")
    e2e_page.keyboard.press("Space")


def test_e2e_12_f1_failed_broadening_fences_banner_keyboard_and_batch_mutations(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.15 Task 2.1: Failed broadening from 51 de -> all (53) fences banner, keyboard, delete, assign."""
    import json

    db = e2e_world.adapter.db
    p_keep = db.create_project(title="Keep Links", slug="keep-links")
    p_target = db.create_project(title="F1 Target", slug="f1-target")
    de_items = [(f"202612200100{i:02d}", f"de-{i:02d}", "de") for i in range(1, 52)]
    en_items = [(f"202612200200{i:02d}", f"en-{i:02d}", "en") for i in range(1, 3)]
    _seed_bulk_sessions(db, de_items + en_items)
    assert db.link_session_to_project(p_keep, de_items[0][0]) is True
    assert db.link_session_to_project(p_keep, en_items[0][0]) is True

    warm_zids = [de_items[0][0], de_items[1][0], en_items[0][0], en_items[1][0]]
    for z in warm_zids:
        e2e_world.server.arbiter.sessions[z] = {"zid": z}
        with e2e_world.server.arbiter.enrichment_queue._lock:
            e2e_world.server.arbiter.enrichment_queue._progressive_generations[z] = 1

    before_db = _snapshot_explorer_db_state(e2e_world.db_path, p_keep, p_target)
    assert len(before_db["active"]) == 53

    e2e_page.goto(e2e_world.admin_url(), wait_until="domcontentloaded")
    e2e_page.get_by_test_id("admin-tab-sessions").click()
    with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions?" in r.url and "language=de" in r.url):
        e2e_page.get_by_test_id("admin-sessions-lang-filter").select_option("de")

    expect(e2e_page.get_by_test_id("admin-session-row")).to_have_count(50)
    expect(e2e_page.locator("#sessions-total-info")).to_have_text("Total: 51 sessions")
    e2e_page.get_by_test_id("admin-master-checkbox").click()
    expect(e2e_page.locator("#sessions-selection-banner")).to_be_visible()
    expect(e2e_page.locator("#btn-select-all-matching")).to_have_text("Select all 51 sessions in library")

    batch_requests: list[tuple[str, str]] = []
    held_all_routes: list = []

    def _observe_batch(route) -> None:
        batch_requests.append((route.request.url, route.request.post_data or ""))
        route.abort()

    def _hold_all_languages(route) -> None:
        if "language=" not in route.request.url:
            held_all_routes.append(route)
            return
        route.continue_()

    def _is_sessions_list_url(url: str) -> bool:
        return "/api/v1/admin/sessions?" in url

    e2e_page.route("**/api/v1/admin/sessions/batch-delete", _observe_batch)
    e2e_page.route("**/api/v1/admin/projects/batch-link", _observe_batch)
    e2e_page.route(_is_sessions_list_url, _hold_all_languages)
    try:
        e2e_page.get_by_test_id("admin-sessions-lang-filter").select_option("")
        expect(e2e_page.locator("#sessions-table-body td.loading-spinner")).to_be_visible()
        assert len(held_all_routes) == 1
        _assert_f1_controls_fenced(e2e_page)
        _attempt_fenced_batch_gestures(e2e_page)
        assert batch_requests == []

        held_all_routes.pop(0).fulfill(
            status=500,
            content_type="application/json",
            body=json.dumps({"error_code": "INVALID_STATE", "message": "Injected list failure"}),
        )
        expect(e2e_page.get_by_test_id("admin-sessions-error")).to_be_visible()
        expect(e2e_page.get_by_test_id("admin-sessions-retry")).to_be_visible()
        expect(e2e_page.locator("#sessions-total-info")).not_to_contain_text("51")
        _assert_f1_controls_fenced(e2e_page)
        _attempt_fenced_batch_gestures(e2e_page)
        assert batch_requests == []
    finally:
        e2e_page.unroute("**/api/v1/admin/sessions/batch-delete", _observe_batch)
        e2e_page.unroute("**/api/v1/admin/projects/batch-link", _observe_batch)
        e2e_page.unroute(_is_sessions_list_url, _hold_all_languages)

    after_db = _snapshot_explorer_db_state(e2e_world.db_path, p_keep, p_target)
    assert after_db == before_db
    for z in warm_zids:
        assert z in e2e_world.server.arbiter.sessions
        with e2e_world.server.arbiter.enrichment_queue._lock:
            assert e2e_world.server.arbiter.enrichment_queue._progressive_generations[z] == 1

    with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions?" in r.url and r.status == 200):
        e2e_page.get_by_test_id("admin-sessions-retry").click()
    expect(e2e_page.get_by_test_id("admin-session-row")).to_have_count(50)
    expect(e2e_page.locator("#sessions-total-info")).to_have_text("Total: 53 sessions")


def test_e2e_12_f1_debounce_modal_invalidation_same_filter_paging_and_stale_409(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.15 Task 2.1: Debounce fences open modals, same-filter paging retains scope, swap yields 409."""
    import json
    from kardenwort_db import KardenwortDB

    db = e2e_world.adapter.db
    db.create_project(title="Assign Fence Target", slug="assign-fence-target")
    de_items = [(f"202612200300{i:02d}", f"fde-{i:02d}", "de") for i in range(1, 6)]
    en_items = [(f"202612200400{i:02d}", f"fen-{i:02d}", "en") for i in range(1, 3)]
    _seed_bulk_sessions(db, de_items + en_items)

    e2e_page.goto(e2e_world.admin_url(), wait_until="domcontentloaded")
    e2e_page.get_by_test_id("admin-tab-sessions").click()
    with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions?" in r.url and "language=de" in r.url):
        e2e_page.get_by_test_id("admin-sessions-lang-filter").select_option("de")
    expect(e2e_page.get_by_test_id("admin-session-row")).to_have_count(5)

    # 1. Debounced search input immediately closes open confirm modal and prevents Enter dispatch
    deb_delete_calls: list[str] = []

    def _obs_deb_delete(route) -> None:
        deb_delete_calls.append(route.request.url)
        route.abort()

    e2e_page.route("**/api/v1/admin/sessions/batch-delete", _obs_deb_delete)
    try:
        e2e_page.get_by_test_id("admin-master-checkbox").click()
        e2e_page.get_by_test_id("admin-batch-delete").click()
        expect(e2e_page.get_by_test_id("admin-confirm-modal")).to_be_visible()
        with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions?" in r.url and "query=fde-01" in r.url):
            e2e_page.get_by_test_id("admin-sessions-search").fill("fde-01")
            expect(e2e_page.get_by_test_id("admin-confirm-modal")).to_be_hidden()
            e2e_page.keyboard.press("Enter")
        assert deb_delete_calls == []
    finally:
        e2e_page.unroute("**/api/v1/admin/sessions/batch-delete", _obs_deb_delete)

    with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions?" in r.url and "query=" not in r.url):
        e2e_page.get_by_test_id("admin-sessions-search").fill("")
    expect(e2e_page.get_by_test_id("admin-session-row")).to_have_count(5)

    # 2. Assignment filter change closes open batch assign modal
    e2e_page.get_by_test_id("admin-master-checkbox").click()
    e2e_page.get_by_test_id("admin-batch-assign").click()
    expect(e2e_page.get_by_test_id("admin-assign-modal")).to_be_visible()
    with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions?" in r.url and "assigned=unassigned" in r.url):
        e2e_page.get_by_test_id("admin-sessions-assign-filter").select_option("unassigned")
    expect(e2e_page.get_by_test_id("admin-assign-modal")).to_be_hidden()

    with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions?" in r.url and "assigned=" not in r.url):
        e2e_page.get_by_test_id("admin-sessions-assign-filter").select_option("")

    # 3. Same-filter paging preserves cross-page selection and exclusions
    e2e_page.evaluate("() => { window.state.sessionsExplorer.pageSize = 3; window.state.sessionsExplorer.page = 1; }")
    with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions?" in r.url and "limit=3" in r.url):
        e2e_page.evaluate("() => window.loadSessionsExplorer(true)")
    expect(e2e_page.get_by_test_id("admin-session-row")).to_have_count(3)
    e2e_page.get_by_test_id("admin-master-checkbox").click()
    e2e_page.locator("#btn-select-all-matching").click()
    excluded_zid = e2e_page.get_by_test_id("admin-session-row").nth(0).get_attribute("data-zid")
    e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{excluded_zid}"] .session-row-checkbox').click()
    expect(e2e_page.locator("#sessions-selected-count")).to_have_text("4 selected")

    with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions?" in r.url and "offset=3" in r.url):
        e2e_page.get_by_test_id("admin-sessions-next").click()
    expect(e2e_page.get_by_test_id("admin-session-row")).to_have_count(2)
    expect(e2e_page.locator("#sessions-selected-count")).to_have_text("4 selected")

    with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions?" in r.url and "offset=0" in r.url):
        e2e_page.get_by_test_id("admin-sessions-prev").click()
    expect(
        e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{excluded_zid}"] .session-row-checkbox')
    ).not_to_be_checked()

    # 4. Concurrent equal-count swap after opening confirm modal yields 409 ROW_STALE with zero retry
    e2e_page.get_by_test_id("admin-batch-clear").click()
    e2e_page.get_by_test_id("admin-master-checkbox").click()
    e2e_page.locator("#btn-select-all-matching").click()
    e2e_page.get_by_test_id("admin-batch-delete").click()
    expect(e2e_page.get_by_test_id("admin-confirm-modal")).to_be_visible()
    expect(e2e_page.get_by_test_id("admin-confirm-message")).to_contain_text("5 session(s)")

    leaving_zid = de_items[0][0]
    joining_zid = "20261220030099"
    assert db.soft_delete_session(leaving_zid) is True
    _seed_bulk_sessions(db, [(joining_zid, "fde-99", "de")])
    for z in [item[0] for item in de_items[1:]] + [joining_zid]:
        e2e_world.server.arbiter.sessions[z] = {"zid": z}
        with e2e_world.server.arbiter.enrichment_queue._lock:
            e2e_world.server.arbiter.enrichment_queue._progressive_generations[z] = 1

    observed_deletes: list[dict] = []

    def _observe_stale_delete(route) -> None:
        observed_deletes.append({
            "body": json.loads(route.request.post_data or "{}"),
            "headers": dict(route.request.headers),
        })
        route.continue_()

    e2e_page.route("**/api/v1/admin/sessions/batch-delete", _observe_stale_delete)
    try:
        with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions/batch-delete" in r.url) as resp_info:
            e2e_page.get_by_test_id("admin-confirm-ok").click()
        assert resp_info.value.status == 409
        expect(e2e_page.locator('[data-testid="admin-toast"][role="alert"]').first).to_be_visible()
    finally:
        e2e_page.unroute("**/api/v1/admin/sessions/batch-delete", _observe_stale_delete)

    assert len(observed_deletes) == 1
    assert observed_deletes[0]["body"] == {"mode": "all_matching", "filter": {"language": "de"}, "excluded_zids": []}
    assert observed_deletes[0]["headers"].get("x-admin-membership-fingerprint")

    ro_db = KardenwortDB(db_path=e2e_world.db_path, read_only=True)
    de_rows, de_total = ro_db.search_sessions(language="de")
    assert de_total == 5
    expected_de = {item[0] for item in de_items[1:]} | {joining_zid}
    assert {r["zid"] for r in de_rows} == expected_de
    for z in expected_de:
        assert z in e2e_world.server.arbiter.sessions
        with e2e_world.server.arbiter.enrichment_queue._lock:
            assert e2e_world.server.arbiter.enrichment_queue._progressive_generations[z] == 1

    # Fresh confirmation after refresh succeeds cleanly
    expect(e2e_page.get_by_test_id("admin-session-row")).to_have_count(3)
    e2e_page.get_by_test_id("admin-master-checkbox").click()
    e2e_page.locator("#btn-select-all-matching").click()
    e2e_page.get_by_test_id("admin-batch-delete").click()
    with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions/batch-delete" in r.url and r.status == 200):
        e2e_page.get_by_test_id("admin-confirm-ok").click()
    assert ro_db.search_sessions(language="de")[1] == 0
    assert ro_db.search_sessions(language="en")[1] == 2


def test_e2e_12_f4_f5_download_browser_drop_unicode_separators_and_metadata_roundtrip(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.15 Tasks 4.2 & 4.5: Authenticated download, browser drop, Unicode separators & tamper rejection."""
    from kardenwort_db import KardenwortDB

    db = e2e_world.adapter.db
    src_zid = "20261220421001"
    db.save_session_bundle(
        session={
            "zid": src_zid,
            "slug": "drop-rt",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "multi",
            "source_raw_text": "  Erster Satz im Haus.  \n\n123!",
        },
        sentences=[
            {
                "session_zid": src_zid,
                "sentence_index": 1,
                "sentence_source": "  Erster Satz im Haus.  ",
                "sentence_destination": "  Main 1.  ",
                "sentence_destination2": "  Pad 1.  ",
                "text_provenance": "live:google",
            },
            {
                "session_zid": src_zid,
                "sentence_index": 2,
                "sentence_source": "123!",
                "sentence_destination": "123-main!",
                "sentence_destination2": "123-pad!",
                "text_provenance": "live:google",
            },
        ],
        words=[
            {
                "session_zid": src_zid,
                "sentence_index": 1,
                "token_order": 3,
                "quotation": "im",
                "inflected_form": "im",
                "lemma": "in",
                "pos": "prep.",
                "word_destination": "\u0432",
                "selected": 1,
                "word_provenance": "live:google",
                "extra_fields": {"Note": "prep-drop-note"},
            },
            {
                "session_zid": src_zid,
                "sentence_index": 1,
                "token_order": 3,
                "quotation": "im",
                "inflected_form": "im",
                "lemma": "dem",
                "pos": "art.",
                "gender": "n",
                "word_destination": "\u0430\u0440\u0442\u0438\u043a\u043b\u044c",
                "selected": 0,
                "word_provenance": "live:google",
                "extra_fields": {"Note": "art-drop-note"},
            },
        ],
    )

    e2e_page.goto(e2e_world.admin_url(), wait_until="domcontentloaded")
    e2e_page.get_by_test_id("admin-tab-sessions").click()
    expect(e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{src_zid}"]')).to_be_visible()

    # Fetch authenticated TSV bytes through the browser context
    dl_text = e2e_page.evaluate(
        """async (args) => {
            const resp = await fetch(`/api/v1/sessions/${args.zid}/tsv`, {
                headers: { 'X-API-Token': args.token },
            });
            if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
            return await resp.text();
        }""",
        {"zid": src_zid, "token": e2e_world.token},
    )
    assert "# kardenwort-desk-tsv-meta:" in dl_text

    def _q(val: str) -> str:
        return '"' + val.replace('"', '""') + '"'

    uni_src = 'Zeile\u2028A\u2029B\u0085C\u000bD\rE\r\nF\n# literal\t"q"'
    uni_dst = "U\u2028V"
    uni_tsv = (
        "\ufeff"
        "TokenOrder\tSentenceSourceIndex\tSentenceSource\tSentenceDestination\t"
        "Quotation\tWordSource\tWordDestination\tDeskSelected\n"
        f"4\t1\t{_q(uni_src)}\t{_q(uni_dst)}\tZeile\tZeile\t\u0441\u0442\u0440\u043e\u043a\u0430\t1\n"
    )
    tampered_text = dl_text.replace("prep-drop-note", "TAMPERED-NOTE", 1)
    assert tampered_text != dl_text

    zid_rt = "20261220421002"
    zid_uni = "20261220421003"
    zid_tampered = "20261220421004"

    e2e_page.evaluate(
        """(spec) => {
            const dt = new DataTransfer();
            for (const item of spec) {
                const file = new File([new Uint8Array(item.bytes)], item.name, { type: 'text/tab-separated-values' });
                dt.items.add(file);
            }
            const zone = document.getElementById('sessions-drop-zone');
            zone.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dt }));
        }""",
        [
            {"name": f"{zid_rt}-roundtrip.de.tsv", "bytes": list(dl_text.encode("utf-8"))},
            {"name": f"{zid_uni}-unicode.de.tsv", "bytes": list(uni_tsv.encode("utf-8"))},
            {"name": f"{zid_tampered}-tampered.de.tsv", "bytes": list(tampered_text.encode("utf-8"))},
        ],
    )

    expect(e2e_page.get_by_test_id("admin-import-result")).to_have_count(3)
    expect(
        e2e_page.locator(f'[data-testid="admin-import-result"][data-filename="{zid_rt}-roundtrip.de.tsv"]')
    ).to_have_attribute("data-outcome", "imported")
    expect(
        e2e_page.locator(f'[data-testid="admin-import-result"][data-filename="{zid_uni}-unicode.de.tsv"]')
    ).to_have_attribute("data-outcome", "imported")
    expect(
        e2e_page.locator(f'[data-testid="admin-import-result"][data-filename="{zid_tampered}-tampered.de.tsv"]')
    ).to_have_attribute("data-outcome", "error")

    ro_db = KardenwortDB(db_path=e2e_world.db_path, read_only=True)
    rt_bundle = ro_db.get_session_bundle(zid_rt)
    assert rt_bundle is not None
    assert rt_bundle["session"]["source_raw_text"] == "  Erster Satz im Haus.  \n\n123!"
    rt_sents = {s["sentence_index"]: s for s in rt_bundle["sentences"]}
    assert sorted(rt_sents) == [1, 2]
    assert rt_sents[1]["sentence_source"] == "  Erster Satz im Haus.  "
    assert rt_sents[2]["sentence_source"] == "123!"
    assert [(w["sentence_index"], w["token_order"], w["lemma"], w["selected"]) for w in rt_bundle["words"]] == [
        (1, 3, "in", 1),
        (1, 3, "dem", 0),
    ]
    assert {w["lemma"]: w["extra_fields"].get("Note") for w in rt_bundle["words"]} == {
        "in": "prep-drop-note",
        "dem": "art-drop-note",
    }

    uni_bundle = ro_db.get_session_bundle(zid_uni)
    assert uni_bundle is not None
    assert uni_bundle["sentences"][0]["sentence_source"] == uni_src
    assert uni_bundle["sentences"][0]["sentence_destination"] == "U\u2028V"
    assert uni_bundle["words"][0]["token_order"] == 4
    assert ro_db.get_session_bundle(zid_tampered) is None


def test_e2e_12_step716_phase3_open_project_retry_identity_and_occurrence_render(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.16 Task 3.2/3.5: Uncertain retry identity, double-dispatch fence, and Desk occurrence parity."""
    import json
    from kardenwort_db import KardenwortDB

    db = e2e_world.adapter.db
    proj_id = db.create_project(title="E2E P3 Book", slug="e2e-p3-book")
    src_zid = "20261221192001"
    db.save_session_bundle(
        session={
            "zid": src_zid,
            "slug": "im-haus-e2e",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "Im Haus.",
        },
        sentences=[
            {
                "session_zid": src_zid,
                "sentence_index": 1,
                "sentence_source": "Im Haus.",
                "sentence_destination": "Main e2e.",
                "sentence_destination2": "Pad e2e.",
                "text_provenance": "live:google",
            }
        ],
        words=[
            {
                "session_zid": src_zid,
                "sentence_index": 1,
                "token_order": 3,
                "quotation": "im",
                "inflected_form": "im",
                "lemma": "in",
                "pos": "prep.",
                "word_destination": "v",
                "selected": 0,
                "word_provenance": "live:google",
            },
            {
                "session_zid": src_zid,
                "sentence_index": 1,
                "token_order": 3,
                "quotation": "im",
                "inflected_form": "im",
                "lemma": "dem",
                "pos": "art.",
                "word_destination": "artikl",
                "selected": 0,
                "word_provenance": "live:deepl",
            },
            {
                "session_zid": src_zid,
                "sentence_index": 1,
                "token_order": 8,
                "quotation": "Haus",
                "inflected_form": "Haus",
                "lemma": "Haus",
                "pos": "n.",
                "word_destination": "dom",
                "selected": 1,
                "word_provenance": "corpus:wordfill",
            },
        ],
    )
    with db.get_connection() as conn:
        db.insert_overview_selections_in_tx(conn, src_zid, [(1, 3)])
    assert db.link_session_to_project(proj_id, src_zid) is True

    e2e_page.goto(e2e_world.admin_url(), wait_until="domcontentloaded")
    open_btn = e2e_page.locator(f'[data-testid="admin-project-open-desk"][data-id="{proj_id}"]')
    expect(open_btn).to_be_visible()

    # 1. Calendar-free UTC rollover across midnight (never produces ...235960)
    rollover = e2e_page.evaluate(
        """() => {
            const origNow = Date.now;
            try {
                const startMs = Date.UTC(2026, 11, 21, 23, 59, 59);
                Date.now = () => startMs;
                const a = _generateMaterializeZid();
                const b = _generateMaterializeZid();
                return [a, b];
            } finally {
                Date.now = origNow;
            }
        }"""
    )
    assert rollover == ["20261221235959", "20261222000000"], rollover

    # Stub window.open to observe popup lifecycle without opening stray windows
    e2e_page.evaluate(
        """() => {
            window.__popups = [];
            window.open = (url) => {
                const p = { initialUrl: url, href: null, closed: false, close() { this.closed = true; } };
                Object.defineProperty(p, 'location', {
                    get() { return { get href() { return p.href; }, set href(v) { p.href = v; } }; }
                });
                window.__popups.push(p);
                return p;
            };
        }"""
    )

    # 2. Double-dispatch fence + lost response after server commit -> retry reuses exact session_zid
    sent_bodies: list[dict] = []
    held_routes: list = []
    drop_next = {"value": True}

    def _intercept_synth(route) -> None:
        body = json.loads(route.request.post_data or "{}")
        sent_bodies.append(body)
        if drop_next["value"]:
            # Hold briefly so second click exercises in-flight fence before server commits & response drops
            held_routes.append(route)
            return
        route.continue_()

    e2e_page.route("**/api/v1/admin/projects/synthesize", _intercept_synth)
    try:
        open_btn.click()
        e2e_page.wait_for_function("() => window.__popups.length === 1")
        # Rapid second click while first POST is in flight must be ignored
        open_btn.click()
        assert len(sent_bodies) == 1
        assert e2e_page.evaluate("() => window.__popups.length") == 1

        # Commit on the real server, then drop the response so browser sees an uncertain network failure
        first_zid = sent_bodies[0]["session_zid"]
        st_commit, pay_commit = e2e_world.api_request(
            "POST",
            "/api/v1/admin/projects/synthesize",
            body={"project_id": proj_id, "materialize": True, "session_zid": first_zid},
        )
        assert st_commit == 200 and pay_commit["data"]["reused"] is False
        drop_next["value"] = False
        held_routes.pop(0).abort("failed")

        expect(e2e_page.locator('[data-testid="admin-toast"][role="alert"]').first).to_be_visible()
        assert e2e_page.evaluate("() => window.__popups[0].closed") is True
        assert e2e_page.evaluate("() => window.__popups[0].href") is None
        retained = e2e_page.evaluate(f"() => window.state.projectMaterialize['{proj_id}'].uncertainZid")
        assert retained == first_zid

        # Retry click sends the exact same session_zid -> server returns reused=true -> navigates once
        with e2e_page.expect_response(
            lambda r: "/api/v1/admin/projects/synthesize" in r.url and r.status == 200
        ) as retry_resp:
            open_btn.click()
        retry_payload = retry_resp.value.json()
        assert retry_payload["data"]["reused"] is True
        assert sent_bodies[1]["session_zid"] == first_zid
        expect(e2e_page.locator('[data-testid="admin-toast"]').first).to_be_visible()
        nav_href = e2e_page.evaluate("() => window.__popups[1].href")
        assert f"session_zid={first_zid}" in nav_href

        # Deliberate new open after confirmed success allocates a distinct fresh ZID
        with e2e_page.expect_response(
            lambda r: "/api/v1/admin/projects/synthesize" in r.url and r.status == 200
        ) as fresh_resp:
            open_btn.click()
        fresh_payload = fresh_resp.value.json()
        fresh_zid = sent_bodies[2]["session_zid"]
        assert fresh_zid != first_zid
        assert fresh_payload["data"]["reused"] is False
    finally:
        e2e_page.unroute("**/api/v1/admin/projects/synthesize", _intercept_synth)

    # 3. Verify cold SQLite preserved (2,3) in/dem, (2,8) Haus, and independent child/Overview selections
    ro_db = KardenwortDB(db_path=e2e_world.db_path, read_only=True)
    snap_bundle = ro_db.get_session_bundle(first_zid)
    assert snap_bundle is not None
    by_key = {(w["sentence_index"], w["token_order"], w["lemma"]): w for w in snap_bundle["words"]}
    assert set(by_key) == {(2, 3, "in"), (2, 3, "dem"), (2, 8, "Haus")}
    assert by_key[(2, 3, "in")]["selected"] == 0
    assert by_key[(2, 3, "dem")]["selected"] == 0
    assert by_key[(2, 8, "Haus")]["selected"] == 1
    assert e2e_world.adapter.get_overview_selection_coords(first_zid) == {(2, 3)}

    # 4. Open materialized Desk page and confirm Overview displays the union (in, dem, Haus)
    #    while sentence tab 2 (chip 3) keeps child-only selection (Haus selected, in/dem unselected)
    e2e_world.open_desk(e2e_page, first_zid)
    tab_overview = e2e_page.get_by_test_id("kw-tab-chip-1")
    tab_overview.click()
    expect(tab_overview).to_have_attribute("aria-selected", "true")
    ov_sel_rows = e2e_page.locator('[data-testid="kw-lemma-row"][data-selected="1"]')
    expect(ov_sel_rows).to_have_count(3)
    joined_ov = " ".join(ov_sel_rows.all_text_contents())
    assert "Haus" in joined_ov and "in" in joined_ov and "dem" in joined_ov, joined_ov

    tab_s2 = e2e_page.get_by_test_id("kw-tab-chip-3")
    tab_s2.click()
    expect(tab_s2).to_have_attribute("aria-selected", "true")
    s2_sel_rows = e2e_page.locator('[data-testid="kw-lemma-row"][data-selected="1"]')
    expect(s2_sel_rows).to_have_count(1)
    assert "Haus" in (s2_sel_rows.first.text_content() or "")


def test_phase4_admin_v2_roundtrip_selections_raw_fallback_and_legacy_notice(e2e_world, e2e_page):
    """Phase 4 Task 4.5: Admin drop preserves v2 selections, falls back to raw upload, and flags legacy TSV."""
    import json

    from kardenwort_db import KardenwortDB

    db = e2e_world.adapter.db
    src_zid = "20261221459001"
    fresh_zid = "20261221459002"
    legacy_zid = "20261221459003"
    raw_zid = "20261221459004"

    db.save_session_bundle(
        session={
            "zid": src_zid,
            "slug": "p4-e2e-v2",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "multi",
            "source_raw_text": "Haus das im Buch.\nEnde.",
        },
        sentences=[
            {
                "session_zid": src_zid,
                "sentence_index": 1,
                "sentence_source": "Haus das im Buch.",
                "sentence_destination": "Дом это в книге.",
            },
            {
                "session_zid": src_zid,
                "sentence_index": 2,
                "sentence_source": "Ende.",
                "sentence_destination": "Конец.",
            },
        ],
        words=[
            {
                "session_zid": src_zid,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Haus",
                "inflected_form": "Haus",
                "lemma": "Haus",
                "word_destination": "dom",
                "selected": 0,
            },
            {
                "session_zid": src_zid,
                "sentence_index": 1,
                "token_order": 2,
                "quotation": "das",
                "inflected_form": "das",
                "lemma": "der",
                "word_destination": "art",
                "selected": 1,
            },
            {
                "session_zid": src_zid,
                "sentence_index": 1,
                "token_order": 5,
                "quotation": "im",
                "inflected_form": "im",
                "lemma": "in",
                "word_destination": "v",
                "selected": 0,
            },
            {
                "session_zid": src_zid,
                "sentence_index": 1,
                "token_order": 5,
                "quotation": "im",
                "inflected_form": "im",
                "lemma": "dem",
                "word_destination": "artikl",
                "selected": 0,
            },
            {
                "session_zid": src_zid,
                "sentence_index": 1,
                "token_order": 8,
                "quotation": "Buch",
                "inflected_form": "Buch",
                "lemma": "Buch",
                "word_destination": "kniga",
                "selected": 1,
            },
        ],
    )
    with db.get_connection() as conn:
        db.insert_overview_selections_in_tx(conn, src_zid, [(1, 5), (1, 8)])

    legacy_tsv = (
        "SentenceSourceIndex\tTokenOrder\tSentenceSource\tQuotation\tWordSource\tWordDestination\tDeskSelected\n"
        "1\t0\tHaus.\tHaus\tHaus\tdom\t1\n"
    )
    # Build ~5.3 MiB backslash-heavy TSV: raw UTF-8 <= 10 MiB, JSON.stringify UTF-8 > 10 MiB
    bs_cell = "\\" * 270_000
    raw_fallback_lines = [
        "SentenceSourceIndex\tTokenOrder\tSentenceSource\tQuotation\tWordSource\tWordDestination\tNote"
    ]
    for idx in range(20):
        raw_fallback_lines.append(f"1\t{idx}\tHaus.\tHaus{idx}\tHaus{idx}\tdom\t{bs_cell}")
    raw_fallback_tsv = "\n".join(raw_fallback_lines) + "\n"
    assert len(raw_fallback_tsv.encode("utf-8")) < 10 * 1024 * 1024
    assert len(json.dumps({"tsv_content": raw_fallback_tsv, "filename": f"{raw_zid}-raw.de.tsv"}).encode("utf-8")) > (
        10 * 1024 * 1024
    )

    e2e_page.goto(e2e_world.admin_url(), wait_until="domcontentloaded")
    e2e_page.get_by_test_id("admin-tab-sessions").click()
    expect(e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{src_zid}"]')).to_be_visible()

    dl_text = e2e_page.evaluate(
        """async (args) => {
            const resp = await fetch(`/api/v1/sessions/${args.zid}/tsv`, {
                headers: { 'X-API-Token': args.token },
            });
            if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
            return await resp.text();
        }""",
        {"zid": src_zid, "token": e2e_world.token},
    )
    assert "# kardenwort-desk-tsv-meta:" in dl_text and '"version":3' in dl_text

    observed_posts: list[tuple[str, str, int]] = []

    def _on_response(resp) -> None:
        if "/api/v1/sessions/import-tsv" in resp.url and resp.request.method == "POST":
            ctype = resp.request.headers.get("content-type", "")
            observed_posts.append((resp.url, ctype, resp.status))

    e2e_page.on("response", _on_response)
    try:
        # 1. Drop v2 + legacy TSV together
        e2e_page.evaluate(
            """(items) => {
                const dt = new DataTransfer();
                for (const item of items) {
                    const file = new File([item.text], item.name, { type: 'text/tab-separated-values' });
                    dt.items.add(file);
                }
                const zone = document.getElementById('sessions-drop-zone');
                zone.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dt }));
            }""",
            [
                {"name": f"{fresh_zid}-v2.de.tsv", "text": dl_text},
                {"name": f"{legacy_zid}-legacy.de.tsv", "text": legacy_tsv},
            ],
        )
        v2_item = e2e_page.locator(f'[data-testid="admin-import-result"][data-filename="{fresh_zid}-v2.de.tsv"]')
        leg_item = e2e_page.locator(f'[data-testid="admin-import-result"][data-filename="{legacy_zid}-legacy.de.tsv"]')
        expect(v2_item).to_have_attribute("data-outcome", "imported")
        expect(v2_item).to_have_attribute("data-overview-mode", "exact_metadata")
        expect(leg_item).to_have_attribute("data-outcome", "imported")
        expect(leg_item).to_have_attribute("data-overview-mode", "unavailable")
        expect(leg_item).to_contain_text("Overview selection history unavailable in legacy TSV")

        # 2. Construct and drop the backslash-heavy TSV in-browser so JSON exceeds 10 MiB -> raw upload fallback
        e2e_page.evaluate(
            """(name) => {
                const bs = '\\\\'.repeat(270000);
                const hdr = 'SentenceSourceIndex\\tTokenOrder\\tSentenceSource\\tQuotation'
                    + '\\tWordSource\\tWordDestination\\tNote';
                const lines = [hdr];
                for (let i = 0; i < 20; i++) {
                    lines.push(`1\\t${i}\\tHaus.\\tHaus${i}\\tHaus${i}\\tdom\\t${bs}`);
                }
                const text = lines.join('\\n') + '\\n';
                const dt = new DataTransfer();
                dt.items.add(new File([text], name, { type: 'text/tab-separated-values' }));
                const zone = document.getElementById('sessions-drop-zone');
                zone.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dt }));
            }""",
            f"{raw_zid}-raw.de.tsv",
        )
        raw_item = e2e_page.locator(f'[data-testid="admin-import-result"][data-filename="{raw_zid}-raw.de.tsv"]')
        expect(raw_item).to_have_attribute("data-outcome", "imported")
    finally:
        e2e_page.remove_listener("response", _on_response)

    assert len(observed_posts) == 3
    assert all(status == 200 for _u, _c, status in observed_posts)
    raw_post = [p for p in observed_posts if f"filename={raw_zid}-raw.de.tsv" in p[0]]
    assert len(raw_post) == 1
    assert "text/tab-separated-values" in raw_post[0][1].lower()

    # 3. Verify independent SQLite state and Desk UI across cold reload for the imported v2 owner
    ro_db = KardenwortDB(db_path=e2e_world.db_path, read_only=True)
    raw_bundle = ro_db.get_session_bundle(raw_zid)
    assert raw_bundle is not None and len(raw_bundle["words"]) == 20
    assert raw_bundle["words"][0]["extra_fields"]["Note"] == bs_cell

    fresh_bundle = ro_db.get_session_bundle(fresh_zid)
    assert fresh_bundle is not None
    by_key = {(w["sentence_index"], w["token_order"], w["lemma"]): w for w in fresh_bundle["words"]}
    assert by_key[(1, 0, "Haus")]["selected"] == 0
    assert by_key[(1, 2, "der")]["selected"] == 1
    assert by_key[(1, 5, "in")]["selected"] == 0
    assert by_key[(1, 5, "dem")]["selected"] == 0
    assert by_key[(1, 8, "Buch")]["selected"] == 1
    assert e2e_world.adapter.get_overview_selection_coords(fresh_zid) == {(1, 5), (1, 8)}

    e2e_world.open_desk(e2e_page, fresh_zid)
    for _pass in range(2):
        tab_overview = e2e_page.get_by_test_id("kw-tab-chip-1")
        tab_overview.click()
        expect(tab_overview).to_have_attribute("aria-selected", "true")
        ov_sel = e2e_page.locator('[data-testid="kw-lemma-row"][data-selected="1"]')
        expect(ov_sel).to_have_count(3)
        ov_text = " ".join(ov_sel.all_text_contents())
        assert "in" in ov_text and "dem" in ov_text and "Buch" in ov_text
        assert "der" not in ov_text and "Haus" not in ov_text

        tab_s1 = e2e_page.get_by_test_id("kw-tab-chip-2")
        tab_s1.click()
        expect(tab_s1).to_have_attribute("aria-selected", "true")
        s1_sel = e2e_page.locator('[data-testid="kw-lemma-row"][data-selected="1"]')
        expect(s1_sel).to_have_count(2)
        s1_text = " ".join(s1_sel.all_text_contents())
        assert "der" in s1_text and "Buch" in s1_text
        assert "Haus" not in s1_text and "dem" not in s1_text
        if _pass == 0:
            e2e_page.reload(wait_until="domcontentloaded")
            expect(e2e_page.get_by_test_id("kw-tab-chip-1")).to_be_visible()


def test_e2e_12_step717_phase2_admin_materialize_invalidation_and_epoch_guard(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.17 Phase 2 Task 2.1: all 4 missed admin mutations clear uncertainZid and guard in-flight race."""
    import json

    db = e2e_world.adapter.db
    proj_id = db.create_project(title="Epoch Guard Book", slug="epoch-guard-book")
    s1 = "20261223103001"
    s2 = "20261223103002"
    s3 = "20261223103003"
    s4 = "20261223103004"
    s5 = "20261223103005"
    for idx, z in enumerate((s1, s2, s3, s4, s5), start=1):
        db.save_session_bundle(
            session={
                "zid": z, "slug": f"epoch-s{idx}",
                "source_language": "de", "target_language": "ru",
                "text_mode": "single", "source_raw_text": f"Satz {idx}.",
            },
            sentences=[{
                "sentence_index": 1, "sentence_source": f"Satz {idx}.",
                "sentence_destination": f"Predlozhenie {idx}.",
            }],
            words=[{
                "sentence_index": 1, "token_order": 0, "quotation": f"Wort{idx}",
                "lemma": f"Wort{idx}", "word_destination": f"slovo{idx}",
            }],
        )
    assert db.link_session_to_project(proj_id, s1) is True
    assert db.soft_delete_session(s5) is True

    e2e_page.goto(e2e_world.admin_url(), wait_until="domcontentloaded")
    open_btn = e2e_page.locator(f'[data-testid="admin-project-open-desk"][data-id="{proj_id}"]')
    expect(open_btn).to_be_visible()

    e2e_page.evaluate(
        """() => {
            window.__popups = [];
            window.open = (url) => {
                const p = { initialUrl: url, href: null, closed: false, close() { this.closed = true; } };
                Object.defineProperty(p, 'location', {
                    get() { return { get href() { return p.href; }, set href(v) { p.href = v; } }; }
                });
                window.__popups.push(p);
                return p;
            };
        }"""
    )

    sent_zids: list[str] = []
    held_routes: list = []
    mode = {"action": "abort"}

    def _intercept_synth(route) -> None:
        body = json.loads(route.request.post_data or "{}")
        sent_zids.append(str(body.get("session_zid") or ""))
        if mode["action"] == "abort":
            route.abort("failed")
            return
        if mode["action"] == "hold":
            held_routes.append(route)
            return
        route.continue_()

    e2e_page.route("**/api/v1/admin/projects/synthesize", _intercept_synth)

    def _arm_uncertain() -> tuple[str, int]:
        mode["action"] = "abort"
        e2e_page.get_by_test_id("admin-tab-tree").click()
        expect(open_btn).to_be_visible()
        prev_len = len(sent_zids)
        open_btn.click()
        e2e_page.wait_for_function(
            f"() => Boolean(window.state.projectMaterialize['{proj_id}'] "
            f"&& !window.state.projectMaterialize['{proj_id}'].inFlight "
            f"&& window.state.projectMaterialize['{proj_id}'].uncertainZid)"
        )
        assert len(sent_zids) == prev_len + 1
        armed = e2e_page.evaluate(f"() => window.state.projectMaterialize['{proj_id}'].uncertainZid")
        epoch = e2e_page.evaluate("() => window.state.adminMutationEpoch")
        assert armed == sent_zids[-1]
        return armed, int(epoch)

    try:
        # 1. Single-session saveAssignProjectModal clears uncertainZid and bumps epoch
        z1, ep1 = _arm_uncertain()
        e2e_page.get_by_test_id("admin-tab-sessions").click()
        row_s2 = e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{s2}"]')
        expect(row_s2).to_be_visible()
        row_s2.get_by_test_id("admin-session-assign").click()
        expect(e2e_page.get_by_test_id("admin-assign-modal")).to_be_visible()
        e2e_page.get_by_test_id("admin-assign-select").select_option(str(proj_id))
        with e2e_page.expect_response(lambda r: "/api/v1/admin/projects/link" in r.url and r.status == 200):
            e2e_page.get_by_test_id("admin-assign-save").click()
        assert e2e_page.evaluate(f"() => window.state.projectMaterialize['{proj_id}'].uncertainZid") is None
        assert e2e_page.evaluate("() => window.state.adminMutationEpoch") > ep1

        # Next open allocates a fresh ZID rather than replaying z1
        mode["action"] = "pass"
        e2e_page.get_by_test_id("admin-tab-tree").click()
        with e2e_page.expect_response(
            lambda r: "/api/v1/admin/projects/synthesize" in r.url and r.status == 200
        ) as fresh_resp:
            open_btn.click()
        assert sent_zids[-1] != z1 and fresh_resp.value.json()["data"]["reused"] is False

        # 2. deleteSessionFromLibrary clears uncertainZid and bumps epoch
        _z2, ep2 = _arm_uncertain()
        e2e_page.get_by_test_id("admin-tab-sessions").click()
        row_s3 = e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{s3}"]')
        expect(row_s3).to_be_visible()
        row_s3.get_by_test_id("admin-session-delete").click()
        expect(e2e_page.get_by_test_id("admin-confirm-modal")).to_be_visible()
        with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions/delete" in r.url and r.status == 200):
            e2e_page.get_by_test_id("admin-confirm-ok").click()
        assert e2e_page.evaluate(f"() => window.state.projectMaterialize['{proj_id}'].uncertainZid") is None
        assert e2e_page.evaluate("() => window.state.adminMutationEpoch") > ep2

        # 3. deleteBatchSelectedSessions clears uncertainZid and bumps epoch
        _z3, ep3 = _arm_uncertain()
        e2e_page.get_by_test_id("admin-tab-sessions").click()
        cb_s4 = e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{s4}"] .session-row-checkbox')
        expect(cb_s4).to_be_visible()
        cb_s4.click()
        e2e_page.get_by_test_id("admin-batch-delete").click()
        expect(e2e_page.get_by_test_id("admin-confirm-modal")).to_be_visible()
        with e2e_page.expect_response(lambda r: "/api/v1/admin/sessions/batch-delete" in r.url and r.status == 200):
            e2e_page.get_by_test_id("admin-confirm-ok").click()
        assert e2e_page.evaluate(f"() => window.state.projectMaterialize['{proj_id}'].uncertainZid") is None
        assert e2e_page.evaluate("() => window.state.adminMutationEpoch") > ep3

        # 4. window.restoreTrash clears uncertainZid and bumps epoch
        _z4, ep4 = _arm_uncertain()
        e2e_page.get_by_test_id("admin-tab-trash").click()
        trash_s5 = e2e_page.locator(f'[data-testid="admin-trash-item"][data-trash-id="{s5}"]')
        expect(trash_s5).to_be_visible()
        with e2e_page.expect_response(lambda r: "/api/v1/admin/trash/restore" in r.url and r.status == 200):
            trash_s5.get_by_test_id("admin-trash-restore").click()
        assert e2e_page.evaluate(f"() => window.state.projectMaterialize['{proj_id}'].uncertainZid") is None
        assert e2e_page.evaluate("() => window.state.adminMutationEpoch") > ep4

        # 5. In-flight openProjectInDesk failure after concurrent mutation cannot arm stale uncertainZid
        mode["action"] = "hold"
        e2e_page.get_by_test_id("admin-tab-tree").click()
        expect(open_btn).to_be_visible()
        open_btn.click()
        e2e_page.wait_for_function(
            f"() => Boolean(window.state.projectMaterialize['{proj_id}'] "
            f"&& window.state.projectMaterialize['{proj_id}'].inFlight)"
        )
        assert len(held_routes) == 1
        stale_zid = sent_zids[-1]

        # Run a real Trash restore while openProjectInDesk is still in-flight
        with e2e_page.expect_response(lambda r: "/api/v1/admin/trash/restore" in r.url and r.status == 200):
            e2e_page.evaluate("(zid) => { void window.restoreTrash('session', zid); }", s3)

        # Now fail the held in-flight synthesize request -> epoch guard refuses to arm stale_zid
        held_routes.pop(0).abort("failed")
        e2e_page.wait_for_function(
            f"() => Boolean(window.state.projectMaterialize['{proj_id}'] "
            f"&& !window.state.projectMaterialize['{proj_id}'].inFlight)"
        )
        assert e2e_page.evaluate(f"() => window.state.projectMaterialize['{proj_id}'].uncertainZid") is None

        # Next click allocates a brand-new session_zid != stale_zid
        mode["action"] = "pass"
        with e2e_page.expect_response(
            lambda r: "/api/v1/admin/projects/synthesize" in r.url and r.status == 200
        ) as post_race_resp:
            open_btn.click()
        assert sent_zids[-1] != stale_zid and post_race_resp.value.json()["data"]["reused"] is False
    finally:
        e2e_page.unroute("**/api/v1/admin/projects/synthesize", _intercept_synth)


def test_e2e_12_step719_f2_tsv_inspector_logical_row_count_and_cancellation(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.19 Phase 4 Task 4.4 (F2): logical row count header, downloaded byte parity, cancellation & geometry."""
    import csv as _csv
    import io as _io
    import threading
    import kardenwort_tsv_contracts as tc

    db = e2e_world.adapter.db
    multi_zid = "20261223440001"
    empty_zid = "20261223440002"
    other_zid = "20261223440003"
    page_errors: list[str] = []
    e2e_page.on("pageerror", lambda err: page_errors.append(str(err)))

    # 2 logical records with a 3-line Note containing #hash continuation, embedded CRLF, and quoted tabs
    multiline_note = 'alpha line\r\n#hash-continuation\t"quoted"\nomega line'
    db.save_session_bundle(
        session={
            "zid": multi_zid, "slug": "f2-multiline", "source_language": "de", "target_language": "en",
            "text_mode": "single", "source_raw_text": "Das Haus.",
        },
        sentences=[{"session_zid": multi_zid, "sentence_index": 1, "sentence_source": "Das Haus."}],
        words=[
            {
                "session_zid": multi_zid, "sentence_index": 1, "token_order": 0, "quotation": "Das",
                "lemma": "der", "word_destination": "the", "selected": 0,
                "extra_fields": {"Note": multiline_note},
            },
            {
                "session_zid": multi_zid, "sentence_index": 1, "token_order": 1, "quotation": "Haus",
                "lemma": "Haus", "word_destination": "house", "selected": 1,
                "extra_fields": {"Note": "second-row"},
            },
        ],
    )
    db.save_session_bundle(
        session={
            "zid": empty_zid, "slug": "f2-empty", "source_language": "de", "target_language": "en",
            "text_mode": "single", "source_raw_text": "Zero words.",
        },
        sentences=[{"session_zid": empty_zid, "sentence_index": 1, "sentence_source": "Zero words."}],
        words=[],
    )
    db.save_session_bundle(
        session={
            "zid": other_zid, "slug": "f2-other", "source_language": "de", "target_language": "en",
            "text_mode": "single", "source_raw_text": "Buch.",
        },
        sentences=[{"session_zid": other_zid, "sentence_index": 1, "sentence_source": "Buch."}],
        words=[{
            "session_zid": other_zid, "sentence_index": 1, "token_order": 0, "quotation": "Buch",
            "lemma": "Buch", "word_destination": "book", "selected": 1,
        }],
    )

    e2e_page.goto(e2e_world.admin_url(), wait_until="domcontentloaded")
    e2e_page.get_by_test_id("admin-tab-sessions").click()
    multi_row = e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{multi_zid}"]')
    empty_row = e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{empty_zid}"]')
    other_row = e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{other_zid}"]')
    expect(multi_row).to_be_visible()
    expect(empty_row).to_be_visible()
    expect(other_row).to_be_visible()

    modal = e2e_page.get_by_test_id("admin-tsv-modal")
    stats = e2e_page.locator("#tsv-modal-stats")
    viewer = e2e_page.get_by_test_id("admin-tsv-viewer")
    dl_btn = e2e_page.locator("#btn-tsv-download")
    close_btn = e2e_page.locator("#btn-tsv-modal-close")

    # 1. Two-record multiline Note -> inspector reports exact 2 rows and downloaded bytes match inspected response!
    with e2e_page.expect_response(lambda r: f"/api/v1/sessions/{multi_zid}/tsv" in r.url and r.status == 200) as r_m:
        multi_row.locator(".btn-view-tsv").click()
    resp_bytes = r_m.value.body()
    assert r_m.value.headers.get("x-desk-tsv-row-count") == "2"
    expect(modal).to_be_visible()
    expect(stats).to_have_attribute("data-row-count-state", "verified")
    expect(stats).to_have_attribute("data-row-count", "2")
    expect(stats).to_contain_text("2 rows |")
    box_verified = stats.bounding_box()
    assert box_verified is not None and box_verified["height"] > 0

    with e2e_page.expect_download() as dl_info:
        dl_btn.click()
    dl_path = dl_info.value.path()
    assert dl_path is not None
    with open(dl_path, "rb") as fh:
        downloaded_bytes = fh.read()
    assert downloaded_bytes == resp_bytes
    dl_text = downloaded_bytes.decode("utf-8")
    assert '"version":3' in dl_text.splitlines()[0]
    _c, _h, logical_rows = tc.parse_logical_tsv_stream(dl_text)
    assert len(logical_rows) == 2
    # Independent stdlib csv.reader confirmation (strip ONLY leading # comment lines, preserve CRLF & quoted #hash!)
    non_comment = dl_text
    while non_comment.startswith("#"):
        non_comment = non_comment.split("\n", 1)[1]
    csv_rows = list(_csv.reader(_io.StringIO(non_comment, newline=""), delimiter="\t"))
    assert len(csv_rows) == 3  # 1 header + 2 logical rows
    assert multiline_note in csv_rows[1]
    close_btn.click()
    expect(modal).to_be_hidden()

    # 2. Empty zero-word session -> exact 0 rows
    with e2e_page.expect_response(lambda r: f"/api/v1/sessions/{empty_zid}/tsv" in r.url and r.status == 200):
        empty_row.locator(".btn-view-tsv").click()
    expect(stats).to_have_attribute("data-row-count-state", "verified")
    expect(stats).to_have_attribute("data-row-count", "0")
    expect(stats).to_contain_text("0 rows |")
    close_btn.click()

    # 3. Missing and invalid X-Desk-TSV-Row-Count headers -> Row count unavailable (box height unchanged!)
    bad_header_cases = [None, "-1", "abc", "2.5", "01", "1, 2", "999999999"]
    for bad_hdr in bad_header_cases:
        def _rewrite_hdr(route, hdr_val=bad_hdr):
            resp = route.fetch()
            hdrs = dict(resp.headers)
            hdrs.pop("x-desk-tsv-row-count", None)
            if hdr_val is not None:
                hdrs["x-desk-tsv-row-count"] = hdr_val
            route.fulfill(status=resp.status, headers=hdrs, body=resp.body())

        e2e_page.route(f"**/api/v1/sessions/{multi_zid}/tsv", _rewrite_hdr)
        try:
            multi_row.locator(".btn-view-tsv").click()
            expect(stats).to_have_attribute("data-row-count-state", "unavailable")
            expect(stats).to_contain_text("Row count unavailable |")
            box_unavail = stats.bounding_box()
            assert box_unavail is not None and abs(box_unavail["height"] - box_verified["height"]) <= 1.0
            close_btn.click()
        finally:
            e2e_page.unroute(f"**/api/v1/sessions/{multi_zid}/tsv", _rewrite_hdr)

    # 4. Late superseded response + close/reopen cannot overwrite active viewer, filename, or count!
    held_stale: list = []
    stale_hit = threading.Event()

    def _hold_multi(route):
        held_stale.append(route)
        stale_hit.set()

    e2e_page.route(f"**/api/v1/sessions/{multi_zid}/tsv", _hold_multi)
    try:
        multi_row.locator(".btn-view-tsv").click()
        assert stale_hit.wait(timeout=5.0)
        close_btn.click()
        expect(modal).to_be_hidden()

        # Reopen a DIFFERENT session (other_zid, 1 row) while multi_zid is still pending
        with e2e_page.expect_response(lambda r: f"/api/v1/sessions/{other_zid}/tsv" in r.url and r.status == 200):
            other_row.locator(".btn-view-tsv").click()
        expect(stats).to_have_attribute("data-row-count", "1")
        active_viewer_before = viewer.input_value()
        active_dl_name = dl_btn.get_attribute("download")
        assert other_zid in active_viewer_before or "Buch" in active_viewer_before

        # Fulfill the stale multi_zid route late (may already be aborted by browser AbortController)
        from playwright.sync_api import Error as PlaywrightError

        stale_route = held_stale.pop(0)
        try:
            stale_route.fulfill(
                status=200,
                headers={"Content-Type": "text/tab-separated-values; charset=utf-8", "X-Desk-TSV-Row-Count": "99"},
                body=b"WordSource\nSTALE_OVERWRITE\n",
            )
        except PlaywrightError:
            pass

        # Active modal MUST remain untouched by the late stale response
        expect(stats).to_have_attribute("data-row-count", "1")
        expect(stats).to_contain_text("1 rows |")
        assert viewer.input_value() == active_viewer_before
        assert dl_btn.get_attribute("download") == active_dl_name
        assert "STALE_OVERWRITE" not in viewer.input_value()
    finally:
        e2e_page.unroute(f"**/api/v1/sessions/{multi_zid}/tsv", _hold_multi)

    assert page_errors == [], page_errors


def test_e2e_12_step720_phase2_upload_diagnostics_inspector_guards_nav_reflow_and_refresh_fence(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.20 Phase 2: upload diagnostics, inspector fallback/copy guards, .nav-tab height, and refresh fence."""
    import threading
    from playwright.sync_api import Error as PlaywrightError

    db = e2e_world.adapter.db
    s1_zid = "20261225200001"
    s2_zid = "20261225200002"
    leg_zid = "20261225200003"
    page_errors: list[str] = []
    e2e_page.on("pageerror", lambda err: page_errors.append(str(err)))

    for z, slug, word in (
        (s1_zid, "p2-s1", "Haus"),
        (s2_zid, "p2-s2", "Buch"),
    ):
        db.save_session_bundle(
            session={
                "zid": z, "slug": slug, "source_language": "de", "target_language": "en",
                "text_mode": "single", "source_raw_text": f"Das {word}.",
            },
            sentences=[{"session_zid": z, "sentence_index": 1, "sentence_source": f"Das {word}."}],
            words=[{
                "session_zid": z, "sentence_index": 1, "token_order": 0,
                "quotation": word, "lemma": word, "word_destination": word.lower(), "selected": 1,
            }],
        )

    e2e_page.goto(e2e_world.admin_url(), wait_until="domcontentloaded")

    # 1. Task 2.3: .nav-tab / .nav-tab.active height invariance (0.0px height reflow across all tabs)
    tab_ids = ("admin-tab-tree", "admin-tab-sessions", "admin-tab-trash")
    measured_heights: dict[str, list[float]] = {tid: [] for tid in tab_ids}
    for active_tid in tab_ids:
        e2e_page.get_by_test_id(active_tid).click()
        for tid in tab_ids:
            box = e2e_page.get_by_test_id(tid).bounding_box()
            assert box is not None and box["height"] > 0
            measured_heights[tid].append(box["height"])
    for tid, heights in measured_heights.items():
        assert max(heights) - min(heights) <= 0.05, (tid, heights)

    # 2. Task 2.1: Admin upload renders escaped Step 7.19 transfer_quality, ambiguous_legacy_headers, and warnings
    e2e_page.get_by_test_id("admin-tab-sessions").click()
    ambig_hdr = "<img_custom>"
    legacy_tsv = (
        f"SentenceSourceIndex\tTokenOrder\tSentenceSource\tQuotation\tWordSource\tWordDestination\t{ambig_hdr}\n"
        "1\t0\tDas Haus.\tHaus\tHaus\thouse\tcustom_val\n"
    )
    e2e_page.evaluate(
        """(item) => {
            const dt = new DataTransfer();
            dt.items.add(new File([item.text], item.name, { type: 'text/tab-separated-values' }));
            const zone = document.getElementById('sessions-drop-zone');
            zone.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dt }));
        }""",
        {"name": f"{leg_zid}-diag.de.tsv", "text": legacy_tsv},
    )
    leg_item = e2e_page.locator(f'[data-testid="admin-import-result"][data-filename="{leg_zid}-diag.de.tsv"]')
    expect(leg_item).to_have_attribute("data-outcome", "imported")
    expect(leg_item).to_have_attribute("data-transfer-quality", "legacy_unversioned_partial")
    diag_box = leg_item.get_by_test_id("admin-import-diagnostics")
    expect(diag_box).to_be_visible()
    expect(diag_box).to_contain_text("transfer_quality=legacy_unversioned_partial")
    expect(diag_box).to_contain_text(f"ambiguous_legacy_headers={ambig_hdr}")
    expect(diag_box).to_contain_text("warnings=")
    assert diag_box.locator("img").count() == 0

    # 3. Task 2.2: Inspector guards placeholder copy (loading + error) & cancels stale fallback download
    e2e_page.evaluate(
        """() => {
            window.__copiedTexts = [];
            window.__blobDownloadNames = [];
            Object.defineProperty(navigator, 'clipboard', {
                configurable: true,
                value: {
                    writeText: async (text) => { window.__copiedTexts.push(String(text)); }
                }
            });
            document.execCommand = () => { window.__copiedTexts.push('EXEC_COMMAND'); return true; };
            const origCreate = document.createElement.bind(document);
            document.createElement = (tag, opts) => {
                const el = origCreate(tag, opts);
                if (String(tag).toLowerCase() === 'a') {
                    const origClick = el.click.bind(el);
                    el.click = () => {
                        if (el.download) window.__blobDownloadNames.push(el.download);
                        return origClick();
                    };
                }
                return el;
            };
        }"""
    )

    s1_row = e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{s1_zid}"]')
    s2_row = e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{s2_zid}"]')
    expect(s1_row).to_be_visible()
    expect(s2_row).to_be_visible()

    modal = e2e_page.get_by_test_id("admin-tsv-modal")
    viewer = e2e_page.get_by_test_id("admin-tsv-viewer")
    copy_btn = e2e_page.locator("#btn-tsv-copy")
    dl_btn = e2e_page.locator("#btn-tsv-download")
    close_btn = e2e_page.locator("#btn-tsv-modal-close")

    held_s1: list = []
    s1_two_hits = threading.Event()
    s1_first_hit = threading.Event()

    def _hold_s1(route) -> None:
        held_s1.append(route)
        s1_first_hit.set()
        if len(held_s1) >= 2:
            s1_two_hits.set()

    e2e_page.route(f"**/api/v1/sessions/{s1_zid}/tsv", _hold_s1)
    try:
        s1_row.locator(".btn-view-tsv").click()
        assert s1_first_hit.wait(timeout=5.0)
        expect(modal).to_be_visible()
        expect(copy_btn).to_be_disabled()
        expect(copy_btn).to_have_attribute("aria-disabled", "true")
        assert viewer.input_value() == "Loading TSV..."

        # Programmatic click while loading MUST NOT copy placeholder
        e2e_page.evaluate("() => document.getElementById('btn-tsv-copy').dispatchEvent(new MouseEvent('click'))")
        assert e2e_page.evaluate("() => window.__copiedTexts.length") == 0

        # Click Download while loading -> triggers fallback fetch bound to active AbortController/reqSeq
        dl_btn.click()
        assert s1_two_hits.wait(timeout=5.0)

        # Dismiss and open s2 before s1 resolves -> aborts/invalidates stale s1 fallback download!
        close_btn.click()
        expect(modal).to_be_hidden()
        with e2e_page.expect_response(lambda r: f"/api/v1/sessions/{s2_zid}/tsv" in r.url and r.status == 200):
            s2_row.locator(".btn-view-tsv").click()
        expect(copy_btn).to_be_enabled()
        expect(copy_btn).to_have_attribute("aria-disabled", "false")

        while held_s1:
            stale_r = held_s1.pop(0)
            try:
                stale_r.fulfill(
                    status=200,
                    headers={"Content-Type": "text/tab-separated-values; charset=utf-8", "X-Desk-TSV-Row-Count": "1"},
                    body=b"WordSource\nSTALE_DL\n",
                )
            except PlaywrightError:
                pass

        # Flush two animation frames and prove stale s1 never triggered blob download
        e2e_page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        assert e2e_page.evaluate("() => window.__blobDownloadNames") == []

        # Loaded s2 CAN be copied and clipboard receives real s2 TSV text
        copy_btn.click()
        e2e_page.wait_for_function("() => window.__copiedTexts.length === 1")
        copied = e2e_page.evaluate("() => window.__copiedTexts[0]")
        assert "Buch" in copied and "Loading TSV" not in copied
        close_btn.click()
    finally:
        e2e_page.unroute(f"**/api/v1/sessions/{s1_zid}/tsv", _hold_s1)

    # Error state keeps #btn-tsv-copy disabled and blocks placeholder copy
    def _fail_s1(route) -> None:
        route.fulfill(
            status=500,
            headers={"Content-Type": "application/json"},
            body='{"ok":false,"error":"Simulated inspector failure"}',
        )

    e2e_page.route(f"**/api/v1/sessions/{s1_zid}/tsv", _fail_s1)
    try:
        s1_row.locator(".btn-view-tsv").click()
        expect(e2e_page.locator("#tsv-modal-stats")).to_have_attribute("data-row-count-state", "error")
        expect(copy_btn).to_be_disabled()
        expect(copy_btn).to_have_attribute("aria-disabled", "true")
        e2e_page.evaluate("() => document.getElementById('btn-tsv-copy').dispatchEvent(new MouseEvent('click'))")
        assert e2e_page.evaluate("() => window.__copiedTexts.length") == 1
        close_btn.click()
    finally:
        e2e_page.unroute(f"**/api/v1/sessions/{s1_zid}/tsv", _fail_s1)

    # 4. Task 2.3: UpdateOperation.refresh() fences overlapping out-of-order refresh calls
    e2e_world.open_desk(e2e_page, s2_zid)
    refresh_res = e2e_page.evaluate(
        """async () => {
            const applied = [];
            const notices = [];
            const pending = [];
            let onReadEnter = null;
            const waitReadEnter = () => new Promise((res) => { onReadEnter = res; });
            const op = window.UpdateOperation.create({
                origin: () => ({ session: '20261225200002' }),
                current: () => true,
                save: () => Promise.resolve(),
                read: () => new Promise((resolve, reject) => {
                    pending.push({ resolve, reject });
                    if (onReadEnter) {
                        const notifyEnter = onReadEnter;
                        onReadEnter = null;
                        notifyEnter();
                    }
                }),
                apply: (data) => { applied.push(data.translatedText); return true; },
                project: () => {},
                notify: (msg, kind) => { notices.push({ msg, kind }); },
                text: () => Promise.resolve(),
                words: () => Promise.resolve(),
                error: (e) => String(e && e.message || e),
            });
            const r1Ready = waitReadEnter();
            const p1 = op.refresh();
            await r1Ready;
            const r2Ready = waitReadEnter();
            const p2 = op.refresh();
            await r2Ready;
            // Resolve newer refresh #2 BEFORE older slow refresh #1
            pending[1].resolve({
                ok: true,
                data: {
                    session_zid: '20261225200002',
                    stage: 'finished',
                    is_finished: true,
                    translatedText: 'NEW_FRESH_R2',
                    rows: {},
                    sentences: [],
                },
            });
            await p2;
            pending[0].resolve({
                ok: true,
                data: {
                    session_zid: '20261225200002',
                    stage: 'finished',
                    is_finished: true,
                    translatedText: 'OLD_STALE_R1',
                    rows: {},
                    sentences: [],
                },
            });
            await p1;

            // Also verify stale refresh failure does not toast over a newer refresh
            const r3Ready = waitReadEnter();
            const p3 = op.refresh();
            await r3Ready;
            const r4Ready = waitReadEnter();
            const p4 = op.refresh();
            await r4Ready;
            pending[3].resolve({
                ok: true,
                data: {
                    session_zid: '20261225200002',
                    stage: 'finished',
                    is_finished: true,
                    translatedText: 'NEW_FRESH_R4',
                    rows: {},
                    sentences: [],
                },
            });
            await p4;
            pending[2].reject(new Error('STALE_R3_FAILURE'));
            await p3;

            return { applied, notices };
        }"""
    )
    assert refresh_res["applied"] == ["NEW_FRESH_R2", "NEW_FRESH_R4"], refresh_res
    assert all("STALE_R3_FAILURE" not in n["msg"] for n in refresh_res["notices"]), refresh_res

    assert page_errors == [], page_errors


def test_step721_phase1_admin_inspector_cached_filename_and_overflow_diag(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.21 Phase 1 (Item 5): cached Content-Disposition filename reuse and (+N more) overflow diagnostics."""
    db = e2e_world.adapter.db
    zid_dl = "20261225210001"
    zid_ov9 = "20261225210002"
    zid_ov6 = "20261225210003"
    page_errors: list[str] = []
    e2e_page.on("pageerror", lambda err: page_errors.append(str(err)))

    db.save_session_bundle(
        session={
            "zid": zid_dl,
            "slug": "stale-row-slug",
            "source_language": "de",
            "target_language": "en",
            "text_mode": "single",
            "source_raw_text": "Das Haus.",
        },
        sentences=[{"session_zid": zid_dl, "sentence_index": 1, "sentence_source": "Das Haus."}],
        words=[{
            "session_zid": zid_dl,
            "sentence_index": 1,
            "token_order": 0,
            "quotation": "Haus",
            "lemma": "Haus",
            "word_destination": "house",
            "selected": 1,
        }],
    )

    e2e_page.goto(e2e_world.admin_url(), wait_until="domcontentloaded")
    e2e_page.get_by_test_id("admin-tab-sessions").click()
    dl_row = e2e_page.locator(f'[data-testid="admin-session-row"][data-zid="{zid_dl}"]')
    expect(dl_row).to_be_visible()

    # Mutate slug in SQLite after table render so server Content-Disposition differs from cached table row slug
    with db.get_connection() as conn:
        conn.execute("UPDATE sessions SET slug = ? WHERE zid = ?;", ("fresh-server-slug", zid_dl))

    e2e_page.evaluate(
        """(targetZid) => {
            window.__blobDownloadNames = [];
            window.__tsvFetchCount = 0;
            const origFetch = window.fetch.bind(window);
            window.fetch = (url, opts) => {
                if (String(url).includes(`/api/v1/sessions/${targetZid}/tsv`)) {
                    window.__tsvFetchCount += 1;
                }
                return origFetch(url, opts);
            };
            const origCreate = document.createElement.bind(document);
            document.createElement = (tag, opts) => {
                const el = origCreate(tag, opts);
                if (String(tag).toLowerCase() === 'a') {
                    const origClick = el.click.bind(el);
                    el.click = () => {
                        if (el.download) window.__blobDownloadNames.push(el.download);
                        return origClick();
                    };
                }
                return el;
            };
        }""",
        zid_dl,
    )

    modal = e2e_page.get_by_test_id("admin-tsv-modal")
    dl_btn = e2e_page.locator("#btn-tsv-download")
    copy_btn = e2e_page.locator("#btn-tsv-copy")
    close_btn = e2e_page.locator("#btn-tsv-modal-close")

    with e2e_page.expect_response(lambda r: f"/api/v1/sessions/{zid_dl}/tsv" in r.url and r.status == 200):
        dl_row.locator(".btn-view-tsv").click()
    expect(modal).to_be_visible()
    expect(e2e_page.locator("#tsv-modal-stats")).to_have_attribute("data-row-count-state", "verified")
    expect(copy_btn).to_be_enabled()

    expected_dl_name = f"{zid_dl}-fresh-server-slug.de.tsv"
    expect(dl_btn).to_have_attribute("download", expected_dl_name)

    # Cached-bytes click MUST reuse Content-Disposition filename without issuing a second network fetch
    dl_btn.click()
    e2e_page.wait_for_function("() => window.__blobDownloadNames.length === 1")
    assert e2e_page.evaluate("() => window.__blobDownloadNames") == [expected_dl_name]
    assert e2e_page.evaluate("() => window.__tsvFetchCount") == 1
    close_btn.click()
    expect(modal).to_be_hidden()

    # Item 5: 9 ambiguous legacy headers show first 6 + (+3 more) via safe textContent; 6 headers show no (+N more)
    nine_custom = [
        "<img_h1>", "CustomH2", "CustomH3", "CustomH4", "CustomH5",
        "CustomH6", "CustomH7", "CustomH8", "CustomH9",
    ]
    six_custom = ["SixH1", "SixH2", "SixH3", "SixH4", "SixH5", "SixH6"]
    base_cols = ["SentenceSourceIndex", "TokenOrder", "SentenceSource", "Quotation", "WordSource", "WordDestination"]
    base_vals = ["1", "0", "Das Haus.", "Haus", "Haus", "house"]
    tsv_9 = "\t".join(base_cols + nine_custom) + "\n" + "\t".join(base_vals + [f"v{i}" for i in range(9)]) + "\n"
    tsv_6 = "\t".join(base_cols + six_custom) + "\n" + "\t".join(base_vals + [f"v{i}" for i in range(6)]) + "\n"

    e2e_page.evaluate(
        """(items) => {
            const dt = new DataTransfer();
            for (const item of items) {
                dt.items.add(new File([item.text], item.name, { type: 'text/tab-separated-values' }));
            }
            const zone = document.getElementById('sessions-drop-zone');
            zone.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dt }));
        }""",
        [
            {"name": f"{zid_ov9}-overflow9.de.tsv", "text": tsv_9},
            {"name": f"{zid_ov6}-exact6.de.tsv", "text": tsv_6},
        ],
    )

    ov9_item = e2e_page.locator(f'[data-testid="admin-import-result"][data-filename="{zid_ov9}-overflow9.de.tsv"]')
    ov6_item = e2e_page.locator(f'[data-testid="admin-import-result"][data-filename="{zid_ov6}-exact6.de.tsv"]')
    expect(ov9_item).to_have_attribute("data-outcome", "imported")
    expect(ov6_item).to_have_attribute("data-outcome", "imported")

    diag9 = ov9_item.get_by_test_id("admin-import-diagnostics")
    expect(diag9).to_be_visible()
    diag9_text = diag9.text_content() or ""
    expected_diag9 = (
        "ambiguous_legacy_headers=<img_h1>, CustomH2, CustomH3, CustomH4, CustomH5, CustomH6 (+3 more)"
    )
    assert expected_diag9 in diag9_text, diag9_text
    assert "CustomH7" not in diag9_text and "CustomH8" not in diag9_text and "CustomH9" not in diag9_text
    assert diag9.locator("img").count() == 0

    diag6 = ov6_item.get_by_test_id("admin-import-diagnostics")
    expect(diag6).to_be_visible()
    diag6_text = diag6.text_content() or ""
    assert "ambiguous_legacy_headers=SixH1, SixH2, SixH3, SixH4, SixH5, SixH6" in diag6_text, diag6_text
    assert diag6_text.find("(+") == -1 or "(+" not in diag6_text, diag6_text

    assert page_errors == [], page_errors


def test_e2e_12_step722_phase3_v3_transfer_import_edit_and_cold_read(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.22 Task 3.5: Import v3 transfer into editable session, edit in Desk, cold-read & re-import original."""
    import urllib.request
    from kardenwort_db import KardenwortDB

    db = e2e_world.adapter.db
    ro_db = KardenwortDB(db_path=db.db_path, read_only=True)
    src_zid = "20261225230501"
    db.save_session_bundle(
        session={
            "zid": src_zid,
            "slug": "transfer-e2e",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "Beim Haus.",
        },
        sentences=[{
            "session_zid": src_zid, "sentence_index": 1,
            "sentence_source": "Beim Haus.", "sentence_destination": "U doma.",
        }],
        words=[
            {
                "session_zid": src_zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "lemma": "bei", "word_destination": "pri", "selected": 0,
            },
            {
                "session_zid": src_zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "lemma": "der", "word_destination": "art", "selected": 1,
            },
            {
                "session_zid": src_zid, "sentence_index": 1, "token_order": 5,
                "quotation": "Haus", "lemma": "Haus", "word_destination": "dom-orig", "selected": 0,
            },
        ],
    )
    with db.get_connection() as conn:
        db.insert_overview_selections_in_tx(conn, src_zid, [(1, 5)], require_table=True)

    # 1. Download authentic v3 transfer bytes
    req_dl = urllib.request.Request(f"{e2e_world.base_url}/api/v1/sessions/{src_zid}/tsv", method="GET")
    req_dl.add_header("X-API-Token", e2e_world.token)
    with urllib.request.urlopen(req_dl, timeout=15) as resp:
        assert resp.status == 200
        v3_bytes = resp.read()
    v3_text = v3_bytes.decode("utf-8")
    assert v3_text.startswith("# kardenwort-desk-tsv-meta:")

    # 2. Drop renamed v3 transfer file in Admin UI to import into a distinct editable SQLite session
    e2e_page.goto(e2e_world.admin_url(), wait_until="domcontentloaded")
    e2e_page.get_by_test_id("admin-tab-sessions").click()
    editable_zid = "20261225230502"
    renamed_filename = f"{editable_zid}-editable-copy.de.tsv"
    e2e_page.evaluate(
        """(item) => {
            const dt = new DataTransfer();
            dt.items.add(new File([item.text], item.name, { type: 'text/tab-separated-values' }));
            const zone = document.getElementById('sessions-drop-zone');
            zone.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dt }));
        }""",
        {"name": renamed_filename, "text": v3_text},
    )
    imp_item = e2e_page.locator(f'[data-testid="admin-import-result"][data-filename="{renamed_filename}"]')
    expect(imp_item).to_have_attribute("data-outcome", "imported")

    # 3. Open the new editable SQLite session in Desk, edit Haus (sparse token_order=5), and Save
    e2e_world.open_desk(e2e_page, editable_zid)
    haus_row = e2e_page.locator('[data-testid="kw-lemma-row"][data-token-order="5"]').first
    trans_cell = haus_row.get_by_test_id("kw-cell-translation")
    trans_cell.dblclick()
    editor = e2e_page.get_by_test_id("kw-cell-editor")
    expect(editor).to_be_visible()
    editor.fill("dom-edited-e2e")
    e2e_page.keyboard.press("Enter")
    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    expect(save_btn).to_be_enabled()
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function("() => window.isDirty() === false")

    # 4. Cold-read edited session from SQLite: edit, sparse coord, contractions, and Overview preserved
    cold_bundle = ro_db.get_session_bundle(editable_zid)
    assert cold_bundle is not None
    by_key = {(w["sentence_index"], w["token_order"], w["lemma"]): w for w in cold_bundle["words"]}
    assert (1, 0, "bei") in by_key and (1, 0, "der") in by_key
    assert by_key[(1, 0, "der")]["selected"] == 1
    assert by_key[(1, 5, "Haus")]["word_destination"] == "dom-edited-e2e"
    assert (1, 5) in e2e_world.adapter.get_overview_selection_coords(editable_zid)

    # Original session untouched and original v3 transfer bytes remain re-importable into a third distinct session
    orig_bundle = ro_db.get_session_bundle(src_zid)
    assert orig_bundle is not None
    orig_by_key = {(w["sentence_index"], w["token_order"], w["lemma"]): w for w in orig_bundle["words"]}
    assert orig_by_key[(1, 5, "Haus")]["word_destination"] == "dom-orig"

    reimp_zid = "20261225230503"
    req_reimp = urllib.request.Request(
        f"{e2e_world.base_url}/api/v1/sessions/import-tsv?session_zid={reimp_zid}",
        data=v3_bytes,
        method="POST",
    )
    req_reimp.add_header("X-API-Token", e2e_world.token)
    with urllib.request.urlopen(req_reimp, timeout=15) as resp2:
        assert resp2.status == 200
    reimp_bundle = ro_db.get_session_bundle(reimp_zid)
    assert reimp_bundle is not None and len(reimp_bundle["words"]) == 3
    assert (1, 5) in e2e_world.adapter.get_overview_selection_coords(reimp_zid)


def test_e2e_12_step723_phase4_admin_project_export_deck_outcomes_and_open_json(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.23 Phase 4 (Task 4.6/A5): Admin exportProjectDeck surfaces open-JSON refusal & uncertain components."""
    import json
    import os
    from pathlib import Path

    db = e2e_world.adapter.db
    pid = db.create_project("AdminDeckA5", slug="admin-deck-a5", description="Admin Desc V1")
    s1 = "20261226061201"
    s2 = "20261226061202"
    for szid, word, trans in ((s1, "Cat", "kot"), (s2, "Dog", "sobaka")):
        e2e_world.adapter.save_session(
            session_zid=szid, slug=f"ad-{szid}", source_language="en", target_language="ru",
            text_mode="single", source_raw_text=f"{word}.",
            sentences=[{"session_zid": szid, "sentence_index": 1, "sentence_source": f"{word}."}],
            words=[{
                "session_zid": szid, "sentence_index": 1, "token_order": 0,
                "quotation": word, "lemma": word, "word_destination": trans, "selected": 1,
            }],
        )
    db.link_session_to_project(pid, s1)

    e2e_page.goto(e2e_world.admin_url(), wait_until="domcontentloaded")
    export_btn = e2e_page.locator(".btn-export-deck").first
    expect(export_btn).to_be_visible()

    # 1. First real click exports 1 word cleanly
    with e2e_page.expect_response(lambda r: "/api/v1/admin/projects/export-deck" in r.url and r.status == 200) as resp1:
        export_btn.click()
    expect(e2e_page.get_by_test_id("admin-toast").last).to_contain_text("1 words")
    data1 = resp1.value.json()["data"]
    tsv_p = Path(data1["tsv_path"])
    json_p = Path(data1["json_path"])
    assert tsv_p.is_file() and json_p.is_file()
    v1_tsv, v1_json = tsv_p.read_bytes(), json_p.read_bytes()

    # 2. Add Dog and hold existing JSON open without delete sharing on Windows -> actionable error toast, 0 auto-replay
    db.link_session_to_project(pid, s2)
    if os.name == "nt":
        seen_posts: list[str] = []
        e2e_page.on("request", lambda req: seen_posts.append(req.url) if "/export-deck" in req.url else None)
        with open(json_p, "r", encoding="utf-8"):
            with e2e_page.expect_response(lambda r: "/api/v1/admin/projects/export-deck" in r.url and r.status == 409):
                export_btn.click()
            err_toast = e2e_page.get_by_test_id("admin-toast").last
            expect(err_toast).to_be_visible()
            toast_txt = err_toast.inner_text()
            assert json_p.name in toast_txt
            assert "_kardenwort_exports" not in toast_txt
            assert tsv_p.read_bytes() == v1_tsv and json_p.read_bytes() == v1_json
            assert len(seen_posts) == 1

        # After closing handle, clicking Export Deck again succeeds cleanly with 2 words
        with e2e_page.expect_response(lambda r: "/api/v1/admin/projects/export-deck" in r.url and r.status == 200):
            export_btn.click()
        expect(e2e_page.get_by_test_id("admin-toast").last).to_contain_text("2 words")
        assert json.loads(json_p.read_text(encoding="utf-8"))["total_words"] == 2

    # 3. Uncertain multi-component paired rollback surfaces operation_id, safe labels & reconciliation without paths
    unc_calls: list[str] = []

    unc_components = [
        {"role": "project_tsv", "label": f"C:\\priv\\_kardenwort_exports\\{tsv_p.name}", "state": "preserved_external"},
        {"role": "project_json", "label": json_p.name, "state": "unchanged"},
    ]
    unc_hint = "Inspect and reconcile affected files for operation pub_admin_99 before retrying export."

    def _uncertain_deck(route) -> None:
        unc_calls.append(route.request.url)
        route.fulfill(
            status=500,
            content_type="application/json",
            body=json.dumps({
                "status": "error",
                "error_code": "DESK_FAILED",
                "message": "Paired export interrupted (pub_admin_99); rollback could not confirm all outputs.",
                "details": {
                    "operation_id": "pub_admin_99",
                    "rollback_state": "uncertain",
                    "components": unc_components,
                    "reconciliation": unc_hint,
                    "export_effects": {
                        "prepared": True,
                        "favorites_saved": True,
                        "import_state": "not_requested",
                        "source_selection_state": "not_run",
                        "operation_id": "pub_admin_99",
                        "components": unc_components,
                        "reconciliation": unc_hint,
                    },
                },
            }),
        )

    e2e_page.route("**/api/v1/admin/projects/export-deck", _uncertain_deck)
    try:
        export_btn.click()
        toast_el = e2e_page.get_by_test_id("admin-toast").last
        expect(toast_el).to_contain_text("pub_admin_99")
        txt = toast_el.inner_text()
        assert f"{tsv_p.name}: preserved_external" in txt
        assert f"{json_p.name}: unchanged" in txt
        assert "reconcile" in txt.lower()
        assert "_kardenwort_exports" not in txt and "C:\\priv" not in txt
        assert len(unc_calls) == 1
    finally:
        e2e_page.unroute("**/api/v1/admin/projects/export-deck", _uncertain_deck)


def test_e2e_12_step723_phase6_a6_v4_admin_roundtrip_diagnostics_and_project_export(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.23 Phase 6 (Tasks 6.2-6.5 / A6): Admin UI v4 drop-import, exact_v4 diagnostics, & Beim project export."""
    import csv
    import json
    import urllib.request
    from pathlib import Path

    db = e2e_world.adapter.db
    src_zid = "20261226061221"
    e2e_world.adapter.save_session(
        session_zid=src_zid,
        slug="beim-admin-v4",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Beim Haus.\nEin Baum.",
        sentences=[
            {
                "session_zid": src_zid, "sentence_index": 1,
                "sentence_source": "Beim Haus.", "sentence_destination": "U doma.",
            },
            {
                "session_zid": src_zid, "sentence_index": 2,
                "sentence_source": "Ein Baum.", "sentence_destination": "Derevo.",
            },
        ],
        words=[
            {
                "session_zid": src_zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "inflected_form": "Beim", "lemma": "bei",
                "pos": "ADP", "word_destination": "at", "selected": 0,
            },
            {
                "session_zid": src_zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "inflected_form": "Beim", "lemma": "der",
                "pos": "DET", "word_destination": "the", "selected": 0,
            },
            {
                "session_zid": src_zid, "sentence_index": 1, "token_order": 1,
                "quotation": "Haus", "inflected_form": "Haus", "lemma": "Haus",
                "pos": "NOUN", "word_destination": "house", "selected": 0,
            },
            {
                "session_zid": src_zid, "sentence_index": 2, "token_order": 0,
                "quotation": "Baum", "inflected_form": "Baum", "lemma": "Baum",
                "pos": "NOUN", "word_destination": "tree", "selected": 0,
            },
        ],
    )
    assert e2e_world.adapter.update_word_selection(
        src_zid, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="der"
    ) is True
    pid = db.create_project("AdminBeimV4", slug="admin-beim-v4")
    db.link_session_to_project(pid, src_zid, order_index=0)

    # 1. Download v4 TSV through admin download alias
    req_dl = urllib.request.Request(f"{e2e_world.base_url}/api/v1/admin/sessions/{src_zid}/tsv", method="GET")
    req_dl.add_header("X-API-Token", e2e_world.token)
    with urllib.request.urlopen(req_dl, timeout=15) as resp:
        assert resp.status == 200
        v4_text = resp.read().decode("utf-8")
    v4_meta = json.loads(v4_text.splitlines()[0][len("# kardenwort-desk-tsv-meta:"):].strip())
    assert v4_meta["version"] == 4

    # 2. Drop v4 TSV in Admin UI -> exact_v4 treated cleanly (no transfer_quality warning note)
    e2e_page.goto(e2e_world.admin_url(), wait_until="domcontentloaded")
    diag_check = e2e_page.evaluate(
        """() => ({
            v4: formatTsvImportDiagnostics({
                transfer_quality: 'exact_v4', ambiguous_legacy_headers: [], warnings: []
            }),
            v3: formatTsvImportDiagnostics({
                transfer_quality: 'exact_v3', ambiguous_legacy_headers: [], warnings: []
            }),
            v2: formatTsvImportDiagnostics({
                transfer_quality: 'historical_v2_partial', ambiguous_legacy_headers: [], warnings: []
            }),
        })"""
    )
    assert diag_check["v4"]["summaryText"] == "", diag_check["v4"]
    assert diag_check["v3"]["summaryText"] == "", diag_check["v3"]
    assert "transfer_quality=historical_v2_partial" in diag_check["v2"]["summaryText"], diag_check["v2"]

    e2e_page.get_by_test_id("admin-tab-sessions").click()
    imp_zid = "20261226061222"
    imp_name = f"{imp_zid}-v4-roundtrip.de.tsv"
    e2e_page.evaluate(
        """(item) => {
            const dt = new DataTransfer();
            dt.items.add(new File([item.text], item.name, { type: 'text/tab-separated-values' }));
            const zone = document.getElementById('sessions-drop-zone');
            zone.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dt }));
        }""",
        {"name": imp_name, "text": v4_text},
    )
    imp_item = e2e_page.locator(f'[data-testid="admin-import-result"][data-filename="{imp_name}"]')
    expect(imp_item).to_have_attribute("data-outcome", "imported")
    expect(imp_item).to_have_attribute("data-transfer-quality", "exact_v4")
    assert "transfer_quality=exact_v4" not in (imp_item.text_content() or "")

    # 3. Export project deck via Admin Projects UI -> ONLY 'der' (1 word) exported
    e2e_page.get_by_test_id("admin-tab-tree").click()
    export_btn = e2e_page.locator(".btn-export-deck").first
    expect(export_btn).to_be_visible()
    with e2e_page.expect_response(
        lambda r: "/api/v1/admin/projects/export-deck" in r.url and r.status == 200
    ) as deck_r:
        export_btn.click()
    deck_data = deck_r.value.json()["data"]
    deck_lines = Path(deck_data["tsv_path"]).read_text(encoding="utf-8").splitlines()
    deck_rows = list(csv.DictReader(deck_lines, delimiter="\t"))
    assert [r["WordSource"] for r in deck_rows] == ["der"]
    assert json.loads(Path(deck_data["json_path"]).read_text(encoding="utf-8"))["total_words"] == 1

    # 4. Open imported v4 session in Desk -> Overview shows ONLY 'der' selected, child flags stay 0
    e2e_world.open_desk(e2e_page, imp_zid)
    e2e_page.get_by_test_id("kw-tab-chip-1").click()
    der_row = e2e_page.locator('[data-testid="kw-lemma-row"]').filter(
        has=e2e_page.locator('[data-testid="kw-cell-lemma"]', has_text="der")
    ).first
    bei_row = e2e_page.locator('[data-testid="kw-lemma-row"]').filter(
        has=e2e_page.locator('[data-testid="kw-cell-lemma"]', has_text="bei")
    ).first
    expect(der_row).to_have_attribute("data-selected", "1")
    expect(bei_row).to_have_attribute("data-selected", "0")
    assert {w["lemma"]: w["selected"] for w in e2e_world.get_words(imp_zid)} == {
        "bei": 0, "der": 0, "Haus": 0, "Baum": 0
    }
