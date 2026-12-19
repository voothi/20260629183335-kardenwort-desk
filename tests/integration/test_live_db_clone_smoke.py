"""Track B WAL-safe online clone smoke suite (--tier clone, excluded from default E3/canonical)."""
from __future__ import annotations

from contextlib import contextmanager
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Iterator
import urllib.error
import urllib.request

import pytest

from kardenwort_controller import ControllerRequestHandler, ProcessSupervisor, SessionArbiter
from kardenwort_db import KardenwortDB
import kardenwort_desk as desk
from kardenwort_isolation import OFFLINE_MOCK_PORT, derive_protected_ports, resolve_testing_port
from kardenwort_state_runtime import refresh_preferences
from tests.live_asset_firewall import (
    allow_live_db_ro_backup,
    expect_firewall_violation,
    load_live_config,
    resolve_live_db_path,
)


pytestmark = pytest.mark.clone

REPO_ROOT = Path(__file__).resolve().parents[2]
CLONE_TOKEN = "track-b-clone-ephemeral-token"
CLONE_HEADERS = [
    "TokenOrder",
    "SentenceSourceIndex",
    "SentenceSource",
    "SentenceDestination",
    "Quotation",
    "WordSource",
    "WordSourceInflectedForm",
    "WordDestination",
    "WordSourceMorphologyAI",
    "WordSourceIPA",
    "WordSourcePOS",
    "WordSourceGender",
    "DeskSelected",
]


class _CloneHttpHandler(ControllerRequestHandler):
    protocol_version = "HTTP/1.0"


def _clone_live_db_wal_safe(live_db: Path, dest_db: Path) -> None:
    """Create a WAL-safe point-in-time snapshot via strictly read-only URI + sqlite3.backup."""
    src_uri = f"{live_db.resolve().as_uri()}?mode=ro"
    with allow_live_db_ro_backup():
        # Defense-in-depth: direct non-URI/RW connect to live DB MUST stay blocked even inside backup scope
        with expect_firewall_violation():
            with pytest.raises(PermissionError, match="Live-Asset Firewall"):
                sqlite3.connect(str(live_db))
        src_conn = sqlite3.connect(src_uri, uri=True)
        try:
            dst_conn = sqlite3.connect(str(dest_db))
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
        finally:
            src_conn.close()


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers or {})
    if data is not None and "Content-Type" not in req_headers:
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        resp = urllib.request.urlopen(req, timeout=10.0)
    except urllib.error.HTTPError as err:
        resp = err
    with resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return resp.status, json.loads(raw)


def _http_text(url: str, *, headers: dict[str, str] | None = None) -> tuple[int, str]:
    req = urllib.request.Request(url, headers=dict(headers or {}), method="GET")
    try:
        resp = urllib.request.urlopen(req, timeout=10.0)
    except urllib.error.HTTPError as err:
        resp = err
    with resp:
        return resp.status, resp.read().decode("utf-8", errors="replace")


def _bind_clone_http_server(
    testing_port: int,
    protected_ports: frozenset[int],
) -> ThreadingHTTPServer:
    blocked = frozenset(protected_ports) | frozenset({OFFLINE_MOCK_PORT})
    if testing_port != 0:
        if testing_port in blocked:
            raise ValueError(f"Clone controller port {testing_port} collides with protected or reserved port")
        return ThreadingHTTPServer(("127.0.0.1", testing_port), _CloneHttpHandler)
    for _ in range(32):
        candidate = ThreadingHTTPServer(("127.0.0.1", 0), _CloneHttpHandler)
        bound = int(candidate.server_address[1])
        if bound not in blocked:
            return candidate
        candidate.server_close()
    raise RuntimeError("Failed to bind isolated clone controller outside protected ports")


@contextmanager
def _clone_controller_server(
    tmp_path: Path,
    clone_db: Path,
    testing_port: int,
    protected_ports: frozenset[int],
) -> Iterator[tuple[str, Any, desk.SqliteStorageAdapter]]:
    base_cfg_path = REPO_ROOT / "config.ini"
    if not base_cfg_path.is_file():
        base_cfg_path = REPO_ROOT / "config.ini.template"
    config, paths, gd, _ = desk.load_config(base_cfg_path)
    results_dir = tmp_path / "results"
    favorites_dir = tmp_path / "favorites"
    results_dir.mkdir(parents=True, exist_ok=True)
    favorites_dir.mkdir(parents=True, exist_ok=True)
    secrets_file = tmp_path / "secrets.ini"
    secrets_file.write_text("", encoding="utf-8")
    offline_url = f"http://127.0.0.1:{OFFLINE_MOCK_PORT}"

    config.read_dict({
        "secrets": {"secrets_file": str(secrets_file)},
        "storage": {"backend": "sqlite", "sqlite_db_path": str(clone_db)},
        "project_structure": {"generated_results_dir": str(results_dir)},
        "settings": {
            "favorites_output_dir": str(favorites_dir),
            "send_to_anki_after_export": "false",
            "save_to_favorites_on_export": "true",
        },
        "server": {"enabled": "true", "host": "127.0.0.1", "api_key": CLONE_TOKEN},
        "services": {
            "spacy_server_url": offline_url,
            "translation_server_url": offline_url,
            "intellifiller_server_url": offline_url,
            "anki_connect_url": offline_url,
        },
    })
    paths = dict(paths)
    paths.update(
        base_dir=tmp_path,
        results_dir=results_dir,
        generated_results_dir=results_dir,
        favorites_output_dir=favorites_dir,
        sqlite_db_path=clone_db,
        storage_backend="sqlite",
    )

    server = _bind_clone_http_server(testing_port, protected_ports)
    server.daemon_threads = True
    bound_port = int(server.server_address[1])
    config.set("server", "port", str(bound_port))
    config.set("server", "controller_port", str(bound_port))

    gd = dict(gd)
    gd.update(
        server_enabled=True,
        server_api_key=CLONE_TOKEN,
        server_host="127.0.0.1",
        server_port=bound_port,
        run_intellifiller=False,
    )
    server.config = config
    server.resolved_paths = paths
    server.goldendict = gd
    server.api_key = CLONE_TOKEN
    server.external_secrets = ()
    server.seq_counter = 0
    server.seq_lock = threading.Lock()
    server.start_time = time.time()
    server.arbiter = SessionArbiter(config, paths, wordfill_cfg={"enabled": False})
    server.arbiter.goldendict = gd
    server.supervisor = ProcessSupervisor(config, paths, enabled=False)
    server.wordfill = desk.resolve_wordfill_config(config, paths)
    adapter = desk.SqliteStorageAdapter(config=config, resolved_paths=paths, db_path=clone_db)
    refresh_preferences(config, paths)
    server.ui_cfg = desk.resolve_ui_config(config)

    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{bound_port}", server, adapter
    finally:
        server.shutdown()
        thread.join(timeout=5.0)
        server.supervisor.job.close()
        server.server_close()


def test_track_b_wal_safe_online_clone_schema_restore_lookup_export_and_receipts(tmp_path: Path):
    """Track B: Online mode=ro backup of live DB validates schema, restore, lookup, save receipt, and export."""
    live_cfg = load_live_config(REPO_ROOT)
    live_db = resolve_live_db_path(REPO_ROOT, live_cfg)
    if not live_db.is_file():
        pytest.skip(f"Live SQLite DB absent at {live_db}")

    protected_ports = derive_protected_ports(live_cfg)
    testing_port = resolve_testing_port(live_cfg, "controller_port", protected_ports)

    clone_db = tmp_path / "live-clone.db"
    _clone_live_db_wal_safe(live_db, clone_db)
    assert clone_db.is_file() and clone_db.stat().st_size > 0

    # 1. Schema, migration idempotency, and integrity_check on the cloned real production DB
    clone_results = tmp_path / "results"
    clone_results.mkdir(parents=True, exist_ok=True)
    db = KardenwortDB(db_path=clone_db, resolved_paths={"results_dir": clone_results})
    with db.get_connection(read_only=True) as conn:
        integrity = [tuple(r) for r in conn.execute("PRAGMA integrity_check;").fetchall()]
        assert integrity == [("ok",)], integrity
        session_count = conn.execute("SELECT COUNT(*) FROM sessions;").fetchone()[0]
        assert session_count >= 0
        sample_row = conn.execute(
            "SELECT s.zid, w.lemma FROM sessions s "
            "JOIN words w ON w.session_zid = s.zid "
            "WHERE s.deleted_at IS NULL AND TRIM(COALESCE(w.lemma, '')) != '' "
            "ORDER BY s.zid DESC LIMIT 1;"
        ).fetchone()

    # 2. Spin up isolated controller against clone DB on a non-colliding [testing] port
    with _clone_controller_server(tmp_path, clone_db, testing_port, protected_ports) as (base_url, server, adapter):
        bound_port = int(server.server_address[1])
        assert bound_port not in protected_ports and bound_port != OFFLINE_MOCK_PORT

        hdrs = {"X-API-Token": CLONE_TOKEN}
        st_health, pay_health = _http_json(f"{base_url}/api/v1/health")
        assert st_health == 200 and pay_health["status"] == "success"

        # 3. Restore a real historical session from the cloned DB and verify wordfill + clean provenance
        if sample_row is not None:
            sample_zid, sample_lemma = str(sample_row[0]), str(sample_row[1])
            restored = adapter.restore_session(sample_zid)
            assert restored["headers"] and restored["data_rows"]
            row_provs = restored.get("row_provenances") or {}
            assert "cached:sqlite" not in row_provs.values()
            candidates = db.find_wordfill_candidates(word=sample_lemma, limit=5)
            assert isinstance(candidates, list)

        # 4. Write, save-receipt, and merged Overview export on a synthetic multi-sentence session in clone
        clone_zid = "20261216980001"
        adapter.save_session(
            session_zid=clone_zid,
            slug="clone-smoke",
            source_language="de",
            target_language="ru",
            text_mode="multi",
            source_raw_text="Das Haus ist alt.\nDas Haus ist gross.",
            comments=[],
            headers=CLONE_HEADERS,
            data_rows=[
                [
                    "0", "1", "Das Haus ist alt.", "Дом старый.", "Haus", "Haus",
                    "Haus", "дом", "", "", "n.", "n", "0",
                ],
                [
                    "1", "1", "Das Haus ist alt.", "Дом старый.", "alt", "alt",
                    "alt", "старый", "", "", "adj.", "", "0",
                ],
                [
                    "0", "2", "Das Haus ist gross.", "Дом большой.", "Haus", "Haus",
                    "Haus", "дом", "", "", "n.", "n", "0",
                ],
            ],
        )

        st_save, pay_save = _http_json(
            f"{base_url}/session/save",
            method="POST",
            headers=hdrs,
            body={
                "session_zid": clone_zid,
                "deltas": [
                    {
                        "row_id": 0,
                        "sentence_idx": 1,
                        "token_order": 0,
                        "column": "DeskSelected",
                        "value": "1",
                    }
                ],
                "language": "de",
            },
        )
        assert st_save == 200, pay_save

        del_req_id = f"{int(time.time()):010d}-{'a' * 32}"
        del_body = {
            "session_zid": clone_zid,
            "deltas": [
                {
                    "row_id": 1,
                    "sentence_idx": 1,
                    "token_order": 1,
                    "column": "_delete",
                    "value": True,
                }
            ],
            "language": "de",
            "save_request_id": del_req_id,
        }
        st_del, pay_del = _http_json(
            f"{base_url}/session/save",
            method="POST",
            headers=hdrs,
            body=del_body,
        )
        assert st_del == 200, pay_del

        st_rec, pay_rec = _http_json(
            f"{base_url}/session/save-receipt",
            method="POST",
            headers=hdrs,
            body=del_body,
        )
        assert st_rec == 200, pay_rec
        rec_data = pay_rec.get("data") or pay_rec
        assert rec_data.get("status") == "committed", pay_rec

        st_tsv, tsv_body = _http_text(f"{base_url}/api/v1/sessions/{clone_zid}/tsv", headers=hdrs)
        assert st_tsv == 200 and "WordSource" in tsv_body and "Haus" in tsv_body

        assert adapter.update_word_selection(clone_zid, 1, 0, True, overview=True) is True
        assert adapter.update_word_selection(clone_zid, 2, 0, True, overview=True) is True

        st_exp, pay_exp = _http_json(
            f"{base_url}/session/export",
            method="POST",
            headers=hdrs,
            body={
                "session_zid": clone_zid,
                "language": "de",
                "overview": True,
            },
        )
        assert st_exp == 200, pay_exp
        assert pay_exp.get("status") == "success", pay_exp
        exp_data = pay_exp.get("data") or {}
        assert exp_data.get("delivery_state") == "favorites_saved", pay_exp
        fav_files = list((tmp_path / "favorites").glob("*"))
        assert len(fav_files) >= 1, fav_files
