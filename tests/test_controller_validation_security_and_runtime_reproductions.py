"""Phase 1 reproductions for CTRL-M9 (strict 400 validation + reword guards),
CTRL-M10 (spawn-tabs origin/redaction + wordfill soft-delete/supersede fencing),
CTRL-M11 (ASCII-only numeric contracts), CTRL-M12 (resolve_results_dir, retry sibling
provenances, WinError 10038 SSE teardown), and CTRL-L13 (_current_view_snapshot validation).
"""
import io
import json
import logging
import sqlite3
import threading
import webbrowser
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

import kardenwort_controller as controller
import kardenwort_desk as desk
from kardenwort_client_views import write_view
from kardenwort_db import KardenwortDB
from kardenwort_events import EventDispatcher
from kardenwort_preference_contract import zoom_value
from kardenwort_state_contract import occurrence_identity
from tests.controller_test_support import (
    DeterministicTranslationHandler,
    controller_lifetime,
    translation_service,
)
from tests.test_preference_commands import preference_world  # noqa: F401
from tests.test_release_boundary_contracts import post


TOKEN = "test-controller-api-key"
HEADERS = [
    "TokenOrder",
    "Quotation",
    "WordSource",
    "WordDestination",
    "WordSourceIPA",
    "WordSourceMorphologyAI",
    "SentenceSourceIndex",
    "SentenceSource",
    "SentenceDestination",
    "DeskSelected",
]


def _http_request(url, path, *, method="GET", body=None, token=TOKEN):
    headers = {}
    if token is not None:
        headers["X-API-Token"] = token
    payload = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        payload = json.dumps(body).encode("utf-8")
    req = Request(url + path, data=payload, headers=headers, method=method)
    try:
        resp = urlopen(req, timeout=10)
    except HTTPError as err:
        resp = err
    with resp:
        raw = resp.read().decode("utf-8", errors="replace")
        ctype = resp.headers.get("Content-Type", "")
        parsed = json.loads(raw) if "application/json" in ctype and raw else raw
        return resp.status, parsed


def _configure_mapping(tmp_path: Path, config, paths):
    mapping_file = tmp_path / "mapping.ini"
    mapping_file.write_text(
        "[fields]\n"
        + "\n".join(HEADERS)
        + "\n[desk_columns]\n"
        "WordSource=lemma\n"
        "WordDestination=word_translation\n"
        "WordSourceIPA=ipa\n"
        "WordSourceMorphologyAI=morphology\n"
        "SentenceSourceIndex=sentence_index\n"
        "SentenceSource=sentence\n"
        "SentenceDestination=sentence_destination\n"
        "DeskSelected=selected\n"
        "[desk_editable]\n"
        "editable_columns=WordDestination,DeskSelected\n",
        encoding="utf-8",
    )
    config.set("settings", "anki_mapping_file", str(mapping_file))
    paths["anki_mapping_file"] = mapping_file
    return mapping_file


def _seed_sqlite_rows(adapter, tmp_path: Path, zid: str, rows, *, text="Das Haus."):
    adapter.save_session(
        session_zid=zid,
        slug=f"m-repro-{zid}",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text=text,
        headers=list(HEADERS),
        data_rows=rows,
        comments=[],
        working_tsv_path=tmp_path / f"{zid}.de.tsv",
        sentences=[{
            "sentence_index": 1,
            "sentence_source": text,
            "sentence_destination": "Дом.",
            "text_provenance": "live:google",
        }],
    )
    return adapter.restore_session(zid)


# ---------------------------------------------------------------------------
# CTRL-M9: Strict 400 validation & reword_session guards
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "route,payload",
    [
        ("/api/v1/admin/sessions/batch-delete", {"mode": "all_matching", "filter": []}),
        ("/api/v1/admin/sessions/batch-delete", {"mode": "all_matching", "filter": {"project_id": True}}),
        ("/api/v1/admin/sessions/batch-delete", {"mode": "all_matching", "filter": {"project_id": "abc"}}),
        ("/api/v1/admin/sessions/batch-delete", {"mode": "all_matching", "excluded_zids": 123}),
        ("/api/v1/admin/sessions/batch-delete", {"mode": "explicit", "session_zids": ["20261128082001"], "excluded_zids": "bad"}),
        ("/api/v1/admin/projects/batch-link", {"project_id": 1, "mode": "all_matching", "filter": []}),
        ("/api/v1/admin/projects/batch-link", {"project_id": 1, "mode": "all_matching", "filter": {"project_id": True}}),
        ("/api/v1/admin/projects/batch-link", {"project_id": 1, "mode": "all_matching", "excluded_zids": 123}),
        ("/api/v1/admin/projects/batch-link", {"project_id": 1, "mode": "explicit", "session_zids": ["20261128082001"], "excluded_zids": "bad"}),
    ],
)
def test_ctrl_m9_batch_delete_and_batch_link_reject_malformed_inputs_with_400(tmp_path, route, payload):
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator, backend="sqlite") as (url, server):
            db = KardenwortDB(config=server.config, resolved_paths=server.resolved_paths)
            db.run_migrations()
            db.create_project(title="Proj", slug="proj")

            status, body = _http_request(url, route, method="POST", body=payload)
            assert status == 400, f"Expected 400 INVALID_PAYLOAD for {route} {payload}, got {status}: {body}"
            assert isinstance(body, dict) and body.get("error_code") == "INVALID_PAYLOAD", body


def test_ctrl_m9_draft_render_invalid_seq_num_returns_400(tmp_path):
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator, backend="sqlite") as (url, server):
            db = KardenwortDB(config=server.config, resolved_paths=server.resolved_paths)
            db.run_migrations()
            draft_zid = "20261128082010"
            with controller._DRAFT_SESSIONS_LOCK:
                controller._DRAFT_SESSIONS[draft_zid] = {
                    "text": "Das Haus.",
                    "language": "de",
                    "text_mode": "single",
                    "theme": "dark",
                }
            try:
                status, body = _http_request(url, f"/session/render?session_zid={draft_zid}&seq_num=abc")
                assert status == 400, f"Expected 400 INVALID_PAYLOAD for invalid draft seq_num, got {status}: {body}"
                assert isinstance(body, dict) and body.get("error_code") == "INVALID_PAYLOAD", body
            finally:
                with controller._DRAFT_SESSIONS_LOCK:
                    controller._DRAFT_SESSIONS.pop(draft_zid, None)


@pytest.mark.parametrize("bad_deltas", [[123], "not-a-list", [{"column": "WordDestination"}, "bad"]])
def test_ctrl_m9_session_save_malformed_deltas_returns_400(tmp_path, bad_deltas):
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator, backend="sqlite") as (url, server):
            _configure_mapping(tmp_path, server.config, server.resolved_paths)
            adapter = desk.SqliteStorageAdapter(server.config, server.resolved_paths)
            server.arbiter.storage_adapter = adapter
            zid = "20261128082011"
            _seed_sqlite_rows(
                adapter, tmp_path, zid,
                [["0", "Haus", "Haus", "дом", "", "", "1", "Das Haus.", "Дом.", "0"]],
            )
            status, body = _http_request(
                url,
                "/session/save",
                method="POST",
                body={"session_zid": zid, "language": "de", "deltas": bad_deltas},
            )
            assert status == 400, f"Expected 400 INVALID_PAYLOAD for deltas={bad_deltas!r}, got {status}: {body}"
            assert isinstance(body, dict) and body.get("error_code") == "INVALID_PAYLOAD", body


@pytest.mark.parametrize("batch_size", ["0", "-3"])
def test_ctrl_m9_reword_session_guards_non_positive_lemma_batch_size(tmp_path, batch_size):
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator, backend="sqlite") as (_url, server):
            _configure_mapping(tmp_path, server.config, server.resolved_paths)
            server.config.set("pipeline", "lemma_reprocess_provider", "google")
            if not server.config.has_section("translation"):
                server.config.add_section("translation")
            server.config.set("translation", "lemma_batch_size", batch_size)
            adapter = desk.SqliteStorageAdapter(server.config, server.resolved_paths)
            server.arbiter.storage_adapter = adapter
            zid = "20261128082012"
            _seed_sqlite_rows(
                adapter, tmp_path, zid,
                [["0", "Haus", "Haus", "", "", "", "1", "Das Haus.", "Дом.", "0"]],
            )
            res = server.arbiter.reword_session(zid, selected_rows=[0], language="de")
            assert res["status"] == "success"
            words = adapter.db.get_words_by_session(zid)
            assert words[0]["word_destination"].startswith("google:")


def test_ctrl_m9_reword_session_skips_empty_lemma_rows_without_keyerror(tmp_path):
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator, backend="sqlite") as (_url, server):
            _configure_mapping(tmp_path, server.config, server.resolved_paths)
            server.config.set("pipeline", "lemma_reprocess_provider", "google")
            adapter = desk.SqliteStorageAdapter(server.config, server.resolved_paths)
            server.arbiter.storage_adapter = adapter
            zid = "20261128082013"
            _seed_sqlite_rows(
                adapter, tmp_path, zid,
                [
                    ["0", "Haus", "Haus", "", "", "", "1", "Das Haus.", "Дом.", "0"],
                    ["1", "---", "   ", "", "", "", "1", "Das Haus.", "Дом.", "0"],
                ],
            )
            res = server.arbiter.reword_session(zid, selected_rows=[0, 1], language="de")
            assert res["status"] == "success"
            words = {w["token_order"]: w for w in adapter.db.get_words_by_session(zid)}
            assert words[0]["word_destination"].startswith("google:")


def test_ctrl_m9_reword_session_handles_concurrent_row_delete_before_provenance_query(tmp_path, monkeypatch):
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator, backend="sqlite") as (_url, server):
            _configure_mapping(tmp_path, server.config, server.resolved_paths)
            server.config.set("pipeline", "lemma_reprocess_provider", "google")
            adapter = desk.SqliteStorageAdapter(server.config, server.resolved_paths)
            server.arbiter.storage_adapter = adapter
            zid = "20261128082014"
            _seed_sqlite_rows(
                adapter, tmp_path, zid,
                [
                    ["0", "Haus", "Haus", "", "", "", "1", "Das Haus.", "Дом.", "0"],
                    ["1", "Baum", "Baum", "дерево", "", "", "1", "Das Haus.", "Дом.", "0"],
                ],
            )
            real_query_provs = controller.reword_query_provenances

            def delete_row_then_query(storage_adapter, session_zid):
                with storage_adapter.db.get_connection() as conn:
                    conn.execute(
                        "DELETE FROM words WHERE session_zid = ? AND sentence_index = 1 AND token_order = 1",
                        (session_zid,),
                    )
                return real_query_provs(storage_adapter, session_zid)

            monkeypatch.setattr(controller, "reword_query_provenances", delete_row_then_query)
            res = server.arbiter.reword_session(zid, selected_rows=[0], language="de")
            assert res["status"] == "success"


# ---------------------------------------------------------------------------
# CTRL-M10: /api/v1/spawn-tabs origin + redaction; wordfill soft-delete fencing
# ---------------------------------------------------------------------------

def test_ctrl_m10_spawn_tabs_rejects_external_origin_strips_tokens_and_redacts_logs(tmp_path, monkeypatch, caplog):
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator, backend="sqlite") as (url, _server):
            opened = []
            monkeypatch.setattr(webbrowser, "open_new_tab", lambda target: opened.append(target) or True)

            with caplog.at_level(logging.WARNING, logger="kardenwort_controller"):
                st_ext, body_ext = _http_request(
                    url,
                    "/api/v1/spawn-tabs",
                    method="POST",
                    body={"urls": ["https://example.com/?token=SECRET_EXT_999"]},
                )
            assert st_ext == 400, f"Expected 400 INVALID_PAYLOAD for external URL, got {st_ext}: {body_ext}"
            assert isinstance(body_ext, dict) and body_ext.get("error_code") == "INVALID_PAYLOAD", body_ext
            assert opened == [], f"External URL must never spawn a tab: {opened}"
            assert "SECRET_EXT_999" not in caplog.text

            same_origin_url = f"{url}/session/render?session_zid=20261128082020&token=SECRET_LOC_888&api_token=SECRET_API_777"
            st_ok, body_ok = _http_request(
                url,
                "/api/v1/spawn-tabs",
                method="POST",
                body={"urls": [same_origin_url]},
            )
            assert st_ok == 200, body_ok
            assert len(opened) == 1
            assert "SECRET_LOC_888" not in opened[0]
            assert "SECRET_API_777" not in opened[0]
            assert "token=" not in opened[0]
            assert "api_token=" not in opened[0]
            assert "SECRET_LOC_888" not in json.dumps(body_ok)
            assert "SECRET_API_777" not in json.dumps(body_ok)

            def failing_open(_target):
                raise RuntimeError("browser launch failed")

            monkeypatch.setattr(webbrowser, "open_new_tab", failing_open)
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="kardenwort_controller"):
                _http_request(
                    url,
                    "/api/v1/spawn-tabs",
                    method="POST",
                    body={"urls": [f"{url}/session/render?session_zid=20261128082020&token=SECRET_LOG_666"]},
                )
            assert "SECRET_LOG_666" not in caplog.text


def test_ctrl_m10_wordfill_stage_aborts_after_session_soft_delete(tmp_path):
    """CTRL-M10: _run_wordfill_stage / _persist_wordfill_updates must fence against
    soft-deleted SQLite sessions and avoid mutating deleted rows.
    """
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator, backend="sqlite") as (_url, server):
            mapping_file = _configure_mapping(tmp_path, server.config, server.resolved_paths)
            adapter = desk.SqliteStorageAdapter(server.config, server.resolved_paths)
            server.arbiter.storage_adapter = adapter
            server.arbiter.wordfill_cfg = {
                "enabled": True,
                "db": adapter.db,
                "sqlite_db_path": adapter.db.db_path,
                "scan_roots": [tmp_path / "empty_roots"],
                "target_quality": "any",
                "target_fallback": True,
                "scan_match_language": True,
            }

            donor_zid = "20261128082021"
            _seed_sqlite_rows(
                adapter, tmp_path, donor_zid,
                [["0", "Apfel", "Apfel", "яблоко", "[ˈapfl̩]", "Subst.Masc", "1", "Der Apfel.", "Яблоко.", "1"]],
                text="Der Apfel.",
            )

            target_zid = "20261128082022"
            restored = _seed_sqlite_rows(
                adapter, tmp_path, target_zid,
                [["0", "Apfel", "Apfel", "", "", "", "1", "Der Apfel.", "", "0"]],
                text="Der Apfel.",
            )
            mapping = desk.load_anki_mapping(mapping_file)
            headers = list(restored["headers"])
            rows = [list(r) for r in restored["data_rows"]]
            roles = desk.get_role_fields(mapping, headers)

            # Soft-delete the target session before Stage 2 wordfill writes execute.
            assert adapter.db.soft_delete_session(target_zid) is True

            server.arbiter.enrichment_queue._run_wordfill_stage(
                server.arbiter, adapter, target_zid, target_zid, True,
                rows, headers, roles, [(1, 0)],
                headers.index("WordSource"), headers.index("WordDestination"),
                "de", target_zid, [],
            )

            with adapter.db.get_connection(read_only=True) as conn:
                row = conn.execute(
                    "SELECT word_destination, ipa FROM words WHERE session_zid = ? AND sentence_index = 1 AND token_order = 0",
                    (target_zid,),
                ).fetchone()
            assert row is not None
            assert (row["word_destination"] or "") == "", (
                f"WordFill mutated a soft-deleted session's word_destination to {row['word_destination']!r}"
            )
            assert (row["ipa"] or "") == ""


# ---------------------------------------------------------------------------
# CTRL-M11: ASCII-only digits
# ---------------------------------------------------------------------------

def test_ctrl_m11_rejects_non_ascii_unicode_digits(preference_world):
    url, server, _path = preference_world
    _configure_mapping(Path(server.resolved_paths["base_dir"]), server.config, server.resolved_paths)

    for raw_zoom in ("١٠٠", "²²"):
        st, body = post(url, "/api/v1/config", {"key": "default_zoom", "value": raw_zoom})
        assert st == 400, f"Expected 400 INVALID_PAYLOAD for default_zoom={raw_zoom!r}, got {st}: {body}"
        assert body.get("error_code") == "INVALID_PAYLOAD", body
        with pytest.raises(ValueError, match="Zoom must be a positive integer"):
            zoom_value(raw_zoom)

    for bad_occ in ({"sentence_idx": "١", "token_order": "٠"}, {"sentence_idx": "²", "token_order": "0"}):
        with pytest.raises(ValueError, match="Missing exact occurrence identity"):
            occurrence_identity(bad_occ)

    adapter = desk.SqliteStorageAdapter(server.config, server.resolved_paths)
    server.arbiter.storage_adapter = adapter
    zid = "20261128082030"
    _seed_sqlite_rows(
        adapter, Path(server.resolved_paths["base_dir"]), zid,
        [["0", "Haus", "Haus", "", "", "", "1", "Das Haus.", "Дом.", "0"]],
    )
    for bad_row_id in ("²", "١"):
        st_retry, body_retry = post(
            url, "/session/retry", {"session_zid": zid, "row_ids": bad_row_id, "language": "de"}
        )
        assert st_retry == 400, f"Expected 400 INVALID_PAYLOAD for retry row_ids={bad_row_id!r}, got {st_retry}: {body_retry}"
        assert body_retry.get("error_code") == "INVALID_PAYLOAD", body_retry


# ---------------------------------------------------------------------------
# CTRL-M12: custom results_dir, retry sibling provenance, WinError 10038 SSE
# ---------------------------------------------------------------------------

def test_ctrl_m12_legacy_tsv_render_uses_resolve_results_dir(tmp_path, monkeypatch):
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator, backend="tsv") as (url, server):
            _configure_mapping(tmp_path, server.config, server.resolved_paths)
            custom_results = tmp_path / "custom_results_dir"
            custom_results.mkdir()
            server.config.set("project_structure", "generated_results_dir", str(custom_results))
            server.resolved_paths["results_dir"] = custom_results
            server.resolved_paths["generated_results_dir"] = custom_results
            server.resolved_paths["kardenwort_workspace"] = tmp_path / "other_workspace"

            zid = "20261128082040"
            tsv_file = custom_results / f"{zid}-custom.de.tsv"
            adapter = desk.get_storage_adapter(server.config, server.resolved_paths)
            adapter.save_session(
                session_zid=zid,
                slug="custom",
                source_language="de",
                target_language="ru",
                text_mode="single",
                source_raw_text="Das Haus.",
                headers=list(HEADERS),
                data_rows=[["0", "Haus", "Haus", "дом", "", "", "1", "Das Haus.", "Дом.", "0"]],
                working_tsv_path=tsv_file,
            )

            captured_paths = []

            def fake_render_flow(*args, **kwargs):
                captured_paths.append(Path(kwargs["tsv_path"]))
                return "<html>ok</html>"

            monkeypatch.setattr(controller, "run_render_flow", fake_render_flow)

            st_post, body_post = _http_request(
                url, "/api/v1/render", method="POST", body={"session_zid": zid, "language": "de"}
            )
            assert st_post == 200, body_post
            st_get, body_get = _http_request(url, f"/session/render?session_zid={zid}")
            assert st_get == 200, body_get

            assert len(captured_paths) == 2
            assert captured_paths[0].parent == custom_results, (
                f"POST /api/v1/render hardcoded workspace/results instead of resolve_results_dir: {captured_paths[0]}"
            )
            assert captured_paths[1].parent == custom_results, (
                f"GET /session/render hardcoded workspace/results instead of resolve_results_dir: {captured_paths[1]}"
            )


def test_ctrl_m12_retry_session_rows_forwards_sibling_provenances(tmp_path):
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator, backend="sqlite") as (_url, server):
            mapping_file = _configure_mapping(tmp_path, server.config, server.resolved_paths)
            adapter = desk.SqliteStorageAdapter(server.config, server.resolved_paths)
            server.arbiter.storage_adapter = adapter
            mapping = desk.load_anki_mapping(mapping_file)

            zid_a = "20261128082041"
            zid_b = "20261128082042"
            restored_a = _seed_sqlite_rows(
                adapter, tmp_path, zid_a,
                [["0", "Haus", "Haus", "", "", "", "1", "Das Haus.", "Дом.", "0"]],
            )
            restored_b = _seed_sqlite_rows(
                adapter, tmp_path, zid_b,
                [["0", "Haus", "Haus", "", "", "", "1", "Das Haus.", "Дом.", "0"]],
            )
            roles = desk.get_role_fields(mapping, restored_b["headers"])
            with server.arbiter._lock:
                for z, rest in ((zid_a, restored_a), (zid_b, restored_b)):
                    server.arbiter.sessions[z] = {
                        "session_zid": z,
                        "language": "de",
                        "headers": list(rest["headers"]),
                        "data_rows": [list(r) for r in rest["data_rows"]],
                        "role_fields": dict(roles),
                        "row_provenances": {},
                        "lock": threading.Lock(),
                    }

            res = server.arbiter.retry_session_rows(zid_a, language="de")
            assert res["status"] == "success"

            sib_words = adapter.db.get_words_by_session(zid_b)
            assert sib_words[0]["word_destination"].startswith("google:")
            assert sib_words[0].get("word_provenance") == "live:google", (
                f"Sibling word_provenance not forwarded by retry_session_rows: {sib_words[0]}"
            )


def test_ctrl_m12_sse_teardown_handles_winerror_10038_cleanly():
    """CTRL-M12: Windows WinError 10038 on cancelled sockets during SSE streaming must be
    treated as a clean disconnect rather than an unhandled OSError.
    """
    dispatcher = EventDispatcher()
    zid = "20261128082043"

    class _WinError10038Stream:
        def __init__(self):
            self.writes = 0

        def write(self, data):
            self.writes += 1
            if self.writes >= 2:
                err = OSError("An operation was attempted on something that is not a socket")
                err.winerror = 10038
                raise err
            return len(data)

        def flush(self):
            pass

    handler = controller.ControllerRequestHandler.__new__(controller.ControllerRequestHandler)
    handler.server = SimpleNamespace(streams=dispatcher)
    handler.wfile = _WinError10038Stream()
    handler.close_connection = False
    handler.send_response = lambda code: None
    handler._send_cors_headers = lambda: None
    handler.send_header = lambda k, v: None
    handler.end_headers = lambda: None

    # Pre-enqueue one event so the second write triggers WinError 10038 immediately.
    orig_register = dispatcher.register

    def register_with_event(session_zid):
        q = orig_register(session_zid)
        q.put({"type": "update", "stage": "translated"})
        return q

    dispatcher.register = register_with_event

    handler._handle_sse_events(zid)
    assert handler.close_connection is True
    assert not dispatcher.has_subscribers(zid)


# ---------------------------------------------------------------------------
# CTRL-L13: _current_view_snapshot validates stored occurrence shapes
# ---------------------------------------------------------------------------

def test_ctrl_l13_current_view_snapshot_validates_stored_occurrence_shapes(tmp_path):
    """CTRL-L13: write_view conflict snapshot (_current_view_snapshot) must validate stored
    active_tokens occurrence shapes consistently with get() and raise sqlite3.DatabaseError
    on corrupt rows instead of leaking invalid objects in ClientViewConflict.current.
    """
    db_path = tmp_path / "views.db"
    mig_dir = Path(__file__).resolve().parent.parent / "schemas" / "migrations"
    db = KardenwortDB(db_path=db_path, migrations_dir=mig_dir)
    db.run_migrations()

    zid = "20261128082050"
    client_id = "d" * 32
    db.save_session_bundle(
        session={
            "zid": zid,
            "slug": "view-shape",
            "source_language": "de",
            "target_language": "ru",
            "source_raw_text": "Haus.",
        },
        sentences=[{"session_zid": zid, "sentence_index": 1, "sentence_source": "Haus."}],
        words=[{
            "session_zid": zid,
            "sentence_index": 1,
            "token_order": 0,
            "quotation": "Haus",
            "lemma": "Haus",
        }],
    )
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO client_view_state(session_zid, client_id, active_card, active_tokens, revision, touched_at) "
            "VALUES (?, ?, 1, ?, 1, 1700000000)",
            (zid, client_id, json.dumps([{"bad_shape": 1}])),
        )
        with pytest.raises(sqlite3.DatabaseError):
            write_view(conn, zid, client_id, 1, [], expected=0, now=1700000000)


# ---------------------------------------------------------------------------
# Hardening reproductions (20261128160124): soft-delete WordFill broadcast,
# non-draft seq_num, spawn-tabs malformed URLs + #token= fragments, CC <= 7
# ---------------------------------------------------------------------------

def test_wordfill_out_of_band_soft_delete_does_not_mutate_or_broadcast_unpersisted_cells(tmp_path, monkeypatch):
    """Out-of-band SQLite soft-delete during WordFill must not mutate rows or emit unpersisted translations."""
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator, backend="sqlite") as (_url, server):
            mapping_file = _configure_mapping(tmp_path, server.config, server.resolved_paths)
            adapter = desk.SqliteStorageAdapter(server.config, server.resolved_paths)
            server.arbiter.storage_adapter = adapter
            server.arbiter.wordfill_cfg = {
                "enabled": True,
                "db": adapter.db,
                "sqlite_db_path": adapter.db.db_path,
                "scan_roots": [tmp_path / "empty_roots"],
                "target_quality": "any",
                "target_fallback": True,
                "scan_match_language": True,
            }

            donor_zid = "20261128160101"
            _seed_sqlite_rows(
                adapter, tmp_path, donor_zid,
                [["0", "Apfel", "Apfel", "яблоко", "[ˈapfl̩]", "Subst.Masc", "1", "Der Apfel.", "Яблоко.", "1"]],
                text="Der Apfel.",
            )

            target_zid = "20261128160102"
            restored = _seed_sqlite_rows(
                adapter, tmp_path, target_zid,
                [["0", "Apfel", "Apfel", "", "", "", "1", "Der Apfel.", "", "0"]],
                text="Der Apfel.",
            )
            mapping = desk.load_anki_mapping(mapping_file)
            headers = list(restored["headers"])
            rows = [list(r) for r in restored["data_rows"]]
            roles = desk.get_role_fields(mapping, headers)

            with server.arbiter._lock:
                server.arbiter.sessions[target_zid] = {
                    "session_zid": target_zid,
                    "language": "de",
                    "headers": list(headers),
                    "data_rows": [list(r) for r in rows],
                    "role_fields": dict(roles),
                    "row_provenances": {},
                    "sentences": [{"sentence_index": 1, "sentence_source": "Der Apfel.", "sentence_destination": ""}],
                    "lock": threading.Lock(),
                }

            real_find_match = controller.find_wordfill_match

            def _soft_delete_on_match(*args, **kwargs):
                match = real_find_match(*args, **kwargs)
                adapter.db.soft_delete_session(target_zid)
                return match

            monkeypatch.setattr(controller, "find_wordfill_match", _soft_delete_on_match)

            emitted = []
            orig_emit = server.arbiter.emit_event
            monkeypatch.setattr(server.arbiter, "emit_event", lambda z, ev: (emitted.append((z, ev)), orig_emit(z, ev)))

            col_lemma = headers.index("WordSource")
            col_word_dest = headers.index("WordDestination")
            col_token_order = headers.index("TokenOrder")

            _stage_err, superseded = server.arbiter.enrichment_queue._run_lemma_stage(
                server.arbiter, adapter, target_zid, target_zid, True,
                rows, headers, roles, [(1, 0)],
                col_lemma, col_word_dest, col_token_order,
                "de", "ru", target_zid, [], "trace-wf-softdel", None, {}, "live:google",
            )

            assert superseded is True
            assert rows[0][col_word_dest] == "", f"WordFill mutated in-memory row after soft-delete: {rows[0]}"
            translated_events = [ev for _, ev in emitted if ev.get("stage") == "translated"]
            assert translated_events == [], f"Broadcasted unpersisted WordFill cells after soft-delete: {translated_events}"


@pytest.mark.parametrize("bad_seq", ["abc", "0", "-1"])
def test_non_draft_session_render_rejects_invalid_seq_num_with_400(tmp_path, bad_seq):
    """GET /session/render for a persisted session must reject invalid seq_num with 400 INVALID_PAYLOAD."""
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator, backend="sqlite") as (url, server):
            _configure_mapping(tmp_path, server.config, server.resolved_paths)
            adapter = desk.SqliteStorageAdapter(server.config, server.resolved_paths)
            server.arbiter.storage_adapter = adapter
            zid = "20261128160103"
            _seed_sqlite_rows(
                adapter, tmp_path, zid,
                [["0", "Haus", "Haus", "дом", "", "", "1", "Das Haus.", "Дом.", "0"]],
            )
            status, body = _http_request(url, f"/session/render?session_zid={zid}&seq_num={bad_seq}")
            assert status == 400, f"Expected 400 INVALID_PAYLOAD for non-draft seq_num={bad_seq!r}, got {status}: {body}"
            assert isinstance(body, dict) and body.get("error_code") == "INVALID_PAYLOAD", body


@pytest.mark.parametrize(
    "payload",
    [
        {"urls": 123},
        {"urls": {"bad": 1}},
        {"urls": "not-a-list"},
        {"urls": [""]},
        {"urls": [None]},
        {"urls": [0]},
    ],
)
def test_spawn_tabs_rejects_non_list_or_falsy_urls_with_400(tmp_path, monkeypatch, payload):
    """POST /api/v1/spawn-tabs must reject non-list or falsy URL entries with 400 INVALID_PAYLOAD."""
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator, backend="sqlite") as (url, _server):
            opened = []
            monkeypatch.setattr(webbrowser, "open_new_tab", lambda target: opened.append(target) or True)

            status, body = _http_request(url, "/api/v1/spawn-tabs", method="POST", body=payload)
            assert status == 400, f"Expected 400 INVALID_PAYLOAD for {payload!r}, got {status}: {body}"
            assert isinstance(body, dict) and body.get("error_code") == "INVALID_PAYLOAD", body
            assert opened == []


def test_spawn_tabs_strips_fragment_tokens_and_redacts_fragment_logs(tmp_path, monkeypatch, caplog):
    """POST /api/v1/spawn-tabs and _redact_url_tokens must strip/redact #token= and #api_token= fragments."""
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator, backend="sqlite") as (url, _server):
            opened = []
            monkeypatch.setattr(webbrowser, "open_new_tab", lambda target: opened.append(target) or True)

            frag_url = f"{url}/session/render?session_zid=20261128160104#token=SECRET_FRAG_999&api_token=SECRET_FRAG_888"
            status, body = _http_request(
                url,
                "/api/v1/spawn-tabs",
                method="POST",
                body={"urls": [frag_url]},
            )
            assert status == 200, body
            assert len(opened) == 1
            assert "SECRET_FRAG_999" not in opened[0]
            assert "SECRET_FRAG_888" not in opened[0]
            assert "token=" not in opened[0]
            assert "SECRET_FRAG_999" not in json.dumps(body)
            assert "SECRET_FRAG_888" not in json.dumps(body)

            redacted = controller._redact_url_tokens(frag_url)
            assert "SECRET_FRAG_999" not in redacted
            assert "SECRET_FRAG_888" not in redacted

            def _failing_open(_target):
                raise RuntimeError(f"launch failed for {frag_url}")

            monkeypatch.setattr(webbrowser, "open_new_tab", _failing_open)
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="kardenwort_controller"):
                _http_request(
                    url,
                    "/api/v1/spawn-tabs",
                    method="POST",
                    body={"urls": [frag_url]},
                )
            assert "SECRET_FRAG_999" not in caplog.text
            assert "SECRET_FRAG_888" not in caplog.text


def test_controller_extracted_helpers_meet_complexity_ceiling():
    """_session_fingerprint, _parse_batch_scope, _parse_retry_row_ids, and _sanitize_spawn_tab_url must satisfy CC <= 7."""
    import ast
    from tests.test_intent_architecture import complexity, functions

    ctrl_path = Path(__file__).resolve().parent.parent / "kardenwort_controller.py"
    tree = ast.parse(ctrl_path.read_text(encoding="utf-8-sig"))
    names = {
        "_session_fingerprint",
        "_parse_batch_scope",
        "_parse_retry_row_ids",
        "_sanitize_spawn_tab_url",
    }
    measured = {node.name: complexity(node) for node in functions(tree) if node.name in names}
    assert set(measured) == names
    assert max(measured.values()) <= 7, f"Controller helpers exceed CC <= 7: {measured}"
