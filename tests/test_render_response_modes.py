import base64
import json
import urllib.error
import urllib.request

import pytest

from tests.controller_test_support import controller_world  # noqa: F401


@pytest.fixture
def running_controller(controller_world):  # noqa: F811
    yield controller_world


def _post_render(server_url: str, path: str, payload: dict, token: str = None, timeout: float = 30.0):
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["X-API-Token"] = token
    req = urllib.request.Request(
        f"{server_url}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, raw, json.loads(raw.decode("utf-8")), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        return exc.code, raw, json.loads(raw.decode("utf-8")), dict(exc.headers)


def _get_endpoint(server_url: str, path: str, token: str = None, timeout: float = 30.0):
    headers = {}
    if token is not None:
        headers["X-API-Token"] = token
    req = urllib.request.Request(f"{server_url}{path}", headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, raw, dict(resp.headers)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        return exc.code, raw, dict(exc.headers)


def test_render_default_response_mode_returns_full_payload(running_controller):
    server_url, server = running_controller
    status, raw, res, _ = _post_render(
        server_url,
        "/api/v1/render",
        {
            "text": "Hello world from default full render mode.",
            "language": "en",
            "text_mode": "single",
            "theme": "dark",
            "bypass_lang_check": True,
        },
        token=server.api_key,
    )
    assert status == 200
    assert res["status"] == "success"
    data = res["data"]
    assert data["ok"] is True
    assert data["zid"]
    assert data["session_zid"] == data["zid"]
    assert isinstance(data["html"], str) and "<html" in data["html"].lower()
    assert isinstance(data["html_b64"], str) and len(data["html_b64"]) > 0
    assert base64.b64decode(data["html_b64"]).decode("utf-8") == data["html"]
    assert data["children"] == []
    assert len(raw) > 100000


def test_render_metadata_mode_initializes_session_without_html(running_controller):
    server_url, server = running_controller
    zid = "20261210092001"
    status, raw, res, headers = _post_render(
        server_url,
        "/api/v1/render",
        {
            "session_zid": zid,
            "zid": zid,
            "text": "Metadata mode initializes a session cleanly.",
            "language": "en",
            "text_mode": "single",
            "theme": "dark",
            "bypass_lang_check": True,
            "response_mode": "metadata",
        },
        token=server.api_key,
    )
    assert status == 200
    assert res["status"] == "success"
    data = res["data"]
    assert data["ok"] is True
    assert data["zid"]
    assert data["session_zid"] == data["zid"]
    assert data["children"] == []
    assert "html" not in data
    assert "html_b64" not in data
    assert len(raw) < 4096
    lower_headers = {k.lower(): v for k, v in headers.items()}
    assert "no-store" in lower_headers.get("cache-control", "")

    # Confirm the session was actually persisted and renders cleanly on GET /session/render
    get_status, get_raw, _ = _get_endpoint(
        server_url,
        f"/session/render?session_zid={data['session_zid']}",
        token=server.api_key,
    )
    assert get_status == 200
    assert b"<html" in get_raw.lower()


def test_render_metadata_mode_preserves_multi_sentence_children(running_controller):
    server_url, server = running_controller
    if not server.config.has_section("sentences_mode"):
        server.config.add_section("sentences_mode")
    server.config.set("sentences_mode", "enabled", "true")
    server.config.set("sentences_mode", "min_sentences", "2")
    server.config.set("sentences_mode", "delivery_mode", "multi_window")

    status, raw, res, _ = _post_render(
        server_url,
        "/api/v1/render",
        {
            "text": "First sentence here. Second sentence follows. Third sentence ends it.",
            "language": "en",
            "text_mode": "single",
            "theme": "dark",
            "bypass_lang_check": True,
            "response_mode": "metadata",
        },
        token=server.api_key,
        timeout=60.0,
    )
    assert status == 200
    assert res["status"] == "success"
    data = res["data"]
    assert data["ok"] is True
    assert "html" not in data
    assert "html_b64" not in data
    assert isinstance(data["children"], list) and len(data["children"]) > 0
    assert "--seq-num" in data["children"]
    assert "--restore" in data["children"]
    assert len(raw) < 4096


def test_render_metadata_mode_preserves_language_mismatch_422(running_controller):
    server_url, server = running_controller
    status, _, res, _ = _post_render(
        server_url,
        "/api/v1/render",
        {
            "text": "Das ist ein schönes deutsches Haus für den Sprachtest.",
            "language": "en",
            "text_mode": "single",
            "theme": "dark",
            "bypass_lang_check": False,
            "response_mode": "metadata",
        },
        token=server.api_key,
    )
    assert status == 422
    assert res["status"] == "error"
    assert res["error_code"] == "LANGUAGE_MISMATCH"
    assert res["details"]["detected_language"] == "de"
    assert res["details"]["expected_language"] == "en"


def test_render_html_b64_mode_omits_duplicate_raw_html(running_controller):
    server_url, server = running_controller
    status, _, res, _ = _post_render(
        server_url,
        "/api/v1/render",
        {
            "text": "Base64 only render mode drops raw html.",
            "language": "en",
            "text_mode": "single",
            "theme": "dark",
            "bypass_lang_check": True,
            "response_mode": "html_b64",
        },
        token=server.api_key,
    )
    assert status == 200
    assert res["status"] == "success"
    data = res["data"]
    assert data["ok"] is True
    assert "html" not in data
    assert isinstance(data["html_b64"], str) and len(data["html_b64"]) > 0
    decoded = base64.b64decode(data["html_b64"]).decode("utf-8")
    assert "<html" in decoded.lower()
    assert data["children"] == []


def test_render_get_query_and_alias_hyphenated_response_mode(running_controller):
    server_url, server = running_controller
    zid = "20261210092002"
    post_status, _, post_res, _ = _post_render(
        server_url,
        "/render",
        {
            "session_zid": zid,
            "text": "Alias render endpoint hyphenated mode check.",
            "language": "en",
            "text_mode": "single",
            "bypass_lang_check": True,
            "response-mode": "html_b64",
        },
        token=server.api_key,
    )
    assert post_status == 200
    assert "html" not in post_res["data"]
    assert len(post_res["data"]["html_b64"]) > 0

    resolved_zid = post_res["data"]["session_zid"]
    get_status, get_raw, _ = _get_endpoint(
        server_url,
        f"/api/v1/render?session_zid={resolved_zid}&response_mode=metadata",
        token=server.api_key,
    )
    assert get_status == 200
    get_res = json.loads(get_raw.decode("utf-8"))
    assert get_res["status"] == "success"
    assert get_res["data"]["ok"] is True
    assert get_res["data"]["session_zid"] == resolved_zid
    assert "html" not in get_res["data"]
    assert "html_b64" not in get_res["data"]


@pytest.mark.parametrize("bad_mode", ["invalid", "", "   ", 123, True, []])
def test_render_invalid_response_mode_fails_fast_without_side_effects(running_controller, bad_mode):
    server_url, server = running_controller
    zid = f"202612100929{abs(hash(repr(bad_mode))) % 90 + 10}"
    status, _, res, _ = _post_render(
        server_url,
        "/api/v1/render",
        {
            "session_zid": zid,
            "text": "Should not be persisted on invalid response_mode.",
            "language": "en",
            "text_mode": "single",
            "bypass_lang_check": True,
            "response_mode": bad_mode,
        },
        token=server.api_key,
    )
    assert status == 400
    assert res["status"] == "error"
    assert res["error_code"] == "INVALID_PAYLOAD"

    # Verify zero session persistence side effects
    get_status, _, _ = _get_endpoint(
        server_url,
        f"/session/render?session_zid={zid}",
        token=server.api_key,
    )
    assert get_status == 404


def test_render_unauthenticated_invalid_response_mode_returns_403_first(running_controller):
    server_url, _ = running_controller
    status, _, res, _ = _post_render(
        server_url,
        "/api/v1/render",
        {
            "text": "Unauthorized request with invalid response_mode.",
            "language": "en",
            "response_mode": "invalid",
        },
        token="wrong-token",
    )
    assert status == 403
    assert res["status"] == "error"
    assert res["error_code"] == "UNAUTHORIZED"
