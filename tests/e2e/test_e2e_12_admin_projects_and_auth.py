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
