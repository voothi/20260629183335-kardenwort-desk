"""Post-stabilization regression tests for OpenSpec change 20261209200806.

Verifies:
  1. 3-tuple shared-coordinate TSV classification merges in _merge_reword_classification_tsv_locked.
  2. IPv6 wildcard '::' -> '::1' ([::1]) normalization across deliver_stage and controller,
     including live delivery against a real Windows AF_INET6 IPV6_V6ONLY=1 listener.
  3. SessionArbiter race reconciliation: preserving concurrent provenances on SQLite/TSV races,
     suppressing SSE update emissions for deleted sibling sessions, TSV save_session race cache
     reconciliation, reword_session col_lemma recomputation and post-reconciliation provenances,
     lock-scoped TSV retry_session_rows sentence retry + skipping stale retry_extra_fields, and
     revision-guarded _cache_retext_result.
  4. Forwarding resolved custom anki-mapping roles= into kardenwort_enrichment.request_batch.
  5. Hardened path redaction in kardenwort_controller.py and anki-tts-cli.py.
  6. Atomic non-hardlink fallback backup visibility (never 0-byte) and single purge_expired_views.
  7. Removal of 'deprecated' field from kardenwort_audio_runtime.execute_owned(..., synthesize=False).
  8. anki-tts-cli.py hardening: deep-copied default config, strict audio_dictionary_lang_map
     validation, RuntimeError on empty fallback bytes, strict bounded hung gTTS workers,
     and AST CC <= 7 compliance across all touched modules.
"""
from __future__ import annotations

import ast
import configparser
import errno
import importlib.util
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

import kardenwort_audio_runtime as audio_rt
import kardenwort_client_views as client_views
import kardenwort_controller as controller
import kardenwort_delivery as delivery
import kardenwort_desk as desk
import kardenwort_enrichment as enrichment
import kardenwort_events as events
import kardenwort_state_backup as state_backup
import kardenwort_state_http as state_http
from kardenwort_controller_lifetime import ControllerHTTPServer
from kardenwort_db import KardenwortDB
from kardenwort_state_runtime import refresh_preferences
from tests.test_audio_cli_concurrency_and_timeout_contracts import SILENCE_MP3
from tests.test_controller_integration import running_controller  # noqa: F401
from tests.test_intent_architecture import complexity, functions
from tests.test_phase1_controller_auth_cache_hardening import (
    HEADERS,
    SESSION_ZID,
    SIBLING_ZID,
    _make_tsv_arbiter,
    _seed_arbiter_cache,
    _seed_sqlite_session,
)


ROOT = Path(__file__).resolve().parents[1]
CLI_PATH = ROOT.parent / "20260119103526-anki-tts-cli" / "anki-tts-cli.py"


def _load_cli_module(name: str):
    spec = importlib.util.spec_from_file_location(name, CLI_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _wait_until(predicate, timeout: float = 5.0, interval: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout
    waiter = threading.Event()
    while time.monotonic() < deadline:
        if predicate():
            return True
        waiter.wait(interval)
    return bool(predicate())


# ---------------------------------------------------------------------------
# 1. Shared-coordinate 3-tuple TSV classification merges
# ---------------------------------------------------------------------------

def test_merge_reword_classification_tsv_locked_preserves_shared_coordinate_sub_lemmas(tmp_path):
    arbiter, results_dir = _make_tsv_arbiter(tmp_path)
    tsv_path = results_dir / f"{SESSION_ZID}.de.tsv"
    headers = [
        "TokenOrder",
        "Quotation",
        "WordSource",
        "SentenceSourceIndex",
        "SentenceSource",
        "WordDestination",
        "Goethe",
    ]
    rows = [
        ["2", "Haustür", "Haus", "1", "Die Haustür klemmt.", "house", ""],
        ["2", "Haustür", "Tür", "1", "Die Haustür klemmt.", "door", ""],
        ["3", "klemmt", "klemmen", "1", "Die Haustür klemmt.", "jam", ""],
    ]
    desk.save_tsv_rows_safely(tsv_path, ["# kardenwort"], headers, rows)
    adapter = desk.get_storage_adapter(arbiter.config, arbiter.resolved_paths)
    role_fields = {
        "sentence_index": "SentenceSourceIndex",
        "lemma": "WordSource",
        "goethe": "Goethe",
    }

    class_updates = [
        {"sentence_index": 1, "token_order": 2, "target_lemma": "Haus", "field": "Goethe", "value": "A1"},
        {"sentence_index": 1, "token_order": 2, "target_lemma": "Tür", "field": "Goethe", "value": "A2"},
        # Ambiguous update without target_lemma on shared coordinate MUST be ignored
        {"sentence_index": 1, "token_order": 2, "field": "Goethe", "value": "COLLIDED"},
        # Unambiguous unique coordinate without target_lemma updates via 2-tuple fallback
        {"sentence_index": 1, "token_order": 3, "field": "Goethe", "value": "B1"},
    ]
    _, out_headers, out_rows = arbiter._merge_reword_classification_tsv_locked(
        adapter, SESSION_ZID, tsv_path, class_updates, role_fields,
    )
    _, disk_headers, disk_rows = desk.load_tsv_rows(tsv_path)
    assert out_headers == disk_headers
    assert out_rows == disk_rows

    col_lemma = disk_headers.index("WordSource")
    col_goethe = disk_headers.index("Goethe")
    by_lemma = {row[col_lemma]: row[col_goethe] for row in disk_rows}
    assert by_lemma == {"Haus": "A1", "Tür": "A2", "klemmen": "B1"}


# ---------------------------------------------------------------------------
# 2. IPv6 wildcard '::' -> '::1' normalization & real AF_INET6 V6ONLY listener
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw_host,expected",
    [
        ("", "127.0.0.1"),
        ("   ", "127.0.0.1"),
        ("0.0.0.0", "127.0.0.1"),
        ("::", "::1"),
        ("[::]", "::1"),
        ("::1", "::1"),
        ("[::1]", "::1"),
        ("127.0.0.1", "127.0.0.1"),
        ("localhost", "localhost"),
    ],
)
def test_normalize_loopback_connect_host_matrix(raw_host, expected):
    assert delivery.normalize_loopback_connect_host(raw_host) == expected


def test_deliver_stage_reaches_real_ipv6_wildcard_v6only_listener(tmp_path):
    token = "ipv6-stage-secret-token"
    cfg, paths, gd, _ = desk.load_config(ROOT / "config.ini")
    db_file = tmp_path / "ipv6_stage.db"
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    cfg.set("storage", "backend", "sqlite")
    cfg.set("storage", "sqlite_path", str(db_file))
    cfg.set("server", "host", "::")
    cfg.set("server", "api_key", token)
    paths["storage_backend"] = "sqlite"
    paths["sqlite_db_path"] = db_file
    paths["results_dir"] = results_dir

    server = ControllerHTTPServer(("::", 0), controller.ControllerRequestHandler)
    assert server.address_family == socket.AF_INET6
    if os.name == "nt":
        assert server.socket.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 1

    cfg.set("server", "controller_port", str(server.server_port))
    cfg.set("server", "port", str(server.server_port))

    dispatcher = events.EventDispatcher.get_instance()
    stream_q = dispatcher.register_stream("ipv6-v6only-stream", [SESSION_ZID])
    with controller._controller_runtime(server):
        server.disable_nagle_algorithm = True
        server.config = cfg
        server.resolved_paths = paths
        server.goldendict = dict(gd, server_host="::", server_port=server.server_port)
        server.api_key = token
        server.seq_counter = 0
        server.seq_lock = threading.Lock()
        server.start_time = 0.0
        server.arbiter = controller.SessionArbiter(cfg, paths)
        server.arbiter.goldendict = server.goldendict
        server.supervisor = controller.ProcessSupervisor(cfg, paths, enabled=False)
        refresh_preferences(cfg, paths)
        server.ui_cfg = desk.resolve_ui_config(cfg)

        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            # 1. deliver_stage with host = '::' MUST connect via http://[::1]:<port>/internal/stage
            local_dispatcher = events.EventDispatcher()
            local_dispatcher.controller_owned = False
            with delivery.controller_producer():
                delivery.deliver_stage(
                    cfg,
                    SESSION_ZID,
                    {"type": "update", "stage": "source", "status": "success"},
                    local_dispatcher,
                )
            ev = stream_q.get(timeout=3.0)
            assert ev["stage"] == "source" and ev["status"] == "success"

            # 2. On Windows IPV6_V6ONLY=1, IPv4 127.0.0.1 is refused while [::1] succeeds
            with urllib.request.urlopen(f"http://[::1]:{server.server_port}/api/v1/health", timeout=3.0) as resp:
                assert resp.status == 200
            if os.name == "nt":
                with pytest.raises((urllib.error.URLError, ConnectionRefusedError, OSError)):
                    urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/api/v1/health", timeout=1.5)
        finally:
            dispatcher.unregister_stream("ipv6-v6only-stream", stream_q)
            server.shutdown()
            thread.join(timeout=5.0)


# ---------------------------------------------------------------------------
# 3. SessionArbiter race reconciliation: provenances, deleted siblings, TSV
#    save/retry/retext, and reword_session col_lemma + post-reconcile metadata
# ---------------------------------------------------------------------------

def test_sibling_propagation_race_preserves_concurrent_provenances(running_controller, monkeypatch):
    _, server, adapter = running_controller
    arbiter = server.arbiter
    init_rows = [
        ["1", "Haus", "Haus", "1", "Das Haus ist alt.", "The house is old.", "", "", "", "0"],
        ["2", "Baum", "Baum", "1", "Das Haus ist alt.", "The house is old.", "", "", "", "0"],
    ]
    _seed_sqlite_session(adapter, SIBLING_ZID, init_rows)
    _seed_arbiter_cache(arbiter, SIBLING_ZID, init_rows)

    orig_batch = adapter.batch_update_words
    entered = threading.Event()
    proceed = threading.Event()

    def hooked_batch(*args, **kwargs):
        entered.set()
        assert proceed.wait(timeout=5.0)
        return orig_batch(*args, **kwargs)

    monkeypatch.setattr(adapter, "batch_update_words", hooked_batch)
    errors = []

    def run_enrich_prop():
        try:
            arbiter.propagate_enrichment_to_siblings(
                {"Haus": {"WordDestination": "house", "WordSourceIPA": "/haʊs/", "word_provenance": "live:intellifiller"}},
                exclude_session_zid=SESSION_ZID,
                language="de",
            )
        except Exception as exc:
            errors.append(exc)

    t = threading.Thread(target=run_enrich_prop)
    t.start()
    assert entered.wait(timeout=5.0)

    # Concurrent writer commits word_provenance='live:google' on row 1 (Baum) and updates cache/revision
    orig_batch(
        session_zid=SIBLING_ZID,
        updates_list=[
            {"sentence_index": 1, "token_order": 2, "target_lemma": "Baum", "field": "word_destination", "value": "tree"},
            {"sentence_index": 1, "token_order": 2, "target_lemma": "Baum", "field": "word_provenance", "value": "live:google"},
        ],
        zid=SIBLING_ZID,
    )
    with arbiter._lock:
        arbiter.sessions[SIBLING_ZID]["row_provenances"][1] = "live:google"
        arbiter.sessions[SIBLING_ZID]["row_provenances"]["1"] = "live:google"
        arbiter._bump_session_revision_locked(SIBLING_ZID)

    proceed.set()
    t.join(timeout=5.0)
    assert not errors, errors

    provs = arbiter.sessions[SIBLING_ZID]["row_provenances"]
    assert provs.get(0) == "live:intellifiller", provs
    assert provs.get(1) == "live:google", f"Race reload clobbered concurrent provenance: {provs}"


def test_sibling_propagation_suppresses_sse_for_deleted_sibling(running_controller, monkeypatch):
    _, server, adapter = running_controller
    arbiter = server.arbiter
    init_rows = [
        ["1", "Haus", "Haus", "1", "Das Haus ist alt.", "The house is old.", "", "", "", "0"],
    ]

    orig_batch = adapter.batch_update_words
    for mode in ("enrichment", "translations"):
        emitted = []
        monkeypatch.setattr(arbiter, "emit_event", lambda zid, payload, out=emitted: out.append((zid, payload)))

        _seed_sqlite_session(adapter, SIBLING_ZID, init_rows)
        _seed_arbiter_cache(arbiter, SIBLING_ZID, init_rows)

        def batch_then_delete(*args, **kwargs):
            res = orig_batch(*args, **kwargs)
            # Soft-delete sibling in DB and bump revision without evicting yet (exercises NOT_FOUND reload)
            adapter.db.soft_delete_session(SIBLING_ZID)
            with arbiter._lock:
                arbiter._bump_session_revision_locked(SIBLING_ZID)
            return res

        monkeypatch.setattr(adapter, "batch_update_words", batch_then_delete)
        if mode == "enrichment":
            arbiter.propagate_enrichment_to_siblings(
                {"Haus": {"WordDestination": "house", "word_provenance": "live:intellifiller"}},
                exclude_session_zid=SESSION_ZID,
                language="de",
            )
        else:
            arbiter.propagate_translations_to_siblings(
                {"Haus": "house"},
                exclude_session_zid=SESSION_ZID,
                language="de",
                lemma_provenances={"Haus": "live:google"},
            )

        assert emitted == [], f"Emitted stale SSE update for deleted sibling in {mode}: {emitted}"
        assert SIBLING_ZID not in arbiter.sessions
        adapter.db.delete_session(SIBLING_ZID)


def test_tsv_save_session_race_reconciles_cache_from_disk(tmp_path, monkeypatch):
    arbiter, results_dir = _make_tsv_arbiter(tmp_path)
    tsv_path = results_dir / f"{SESSION_ZID}.de.tsv"
    init_rows = [
        ["1", "Haus", "Haus", "1", "Das Haus ist alt.", "The house is old.", "house", "", "", "0"],
        ["2", "Baum", "Baum", "1", "Das Haus ist alt.", "The house is old.", "tree", "", "", "0"],
    ]
    desk.save_tsv_rows_safely(tsv_path, ["# kardenwort"], list(HEADERS), [list(r) for r in init_rows])
    _seed_arbiter_cache(arbiter, SESSION_ZID, init_rows, tsv_path=tsv_path)

    orig_edit_save = controller.core_edit_save

    def raced_save(*args, **kwargs):
        res = orig_edit_save(*args, **kwargs)
        # Simulate another TSV writer bumping session revision right before _publish_save_snapshot
        with arbiter._lock:
            arbiter._bump_session_revision_locked(SESSION_ZID)
        return res

    monkeypatch.setattr(controller, "core_edit_save", raced_save)
    arbiter.save_session(
        session_zid=SESSION_ZID,
        deltas=[{"row_id": 1, "token_order": 2, "sentence_idx": 1, "column": "DeskSelected", "value": "1"}],
        language="de",
    )

    cached_headers = arbiter.sessions[SESSION_ZID]["headers"]
    cached_rows = arbiter.sessions[SESSION_ZID]["data_rows"]
    by_lemma = {r[cached_headers.index("WordSource")]: r for r in cached_rows}
    assert by_lemma["Baum"][cached_headers.index("DeskSelected")] == "1", (
        f"TSV save_session race left cached row stale vs disk: {cached_rows}"
    )


def test_reword_session_recomputes_col_lemma_on_reordered_headers_and_post_reconciles_provenances(
    running_controller, monkeypatch
):
    _, server, adapter = running_controller
    arbiter = server.arbiter
    arbiter.config.set("pipeline", "lemma_reprocess_provider", "intellifiller")

    init_rows = [
        ["1", "Haus", "Haus", "1", "Das Haus ist alt.", "The house is old.", "old_house", "", "", "0"],
        ["2", "Baum", "Baum", "1", "Das Haus ist alt.", "The house is old.", "old_tree", "", "", "0"],
    ]
    _seed_sqlite_session(adapter, SESSION_ZID, init_rows)
    _seed_arbiter_cache(arbiter, SESSION_ZID, init_rows)

    # Reordered output headers moving WordSource from index 2 -> index 0
    reordered_headers = [
        "WordSource",
        "TokenOrder",
        "Quotation",
        "SentenceSourceIndex",
        "SentenceSource",
        "SentenceDestination",
        "WordDestination",
        "WordSourceIPA",
        "WordSourceMorphologyAI",
        "DeskSelected",
    ]
    reordered_rows = [
        ["Haus", "1", "Haus", "1", "Das Haus ist alt.", "The house is old.", "new_house", "/haʊs/", "", "0"],
        ["Baum", "2", "Baum", "1", "Das Haus ist alt.", "The house is old.", "old_tree", "", "", "0"],
    ]

    def fake_enrich_if(*, session_zid, **kwargs):
        with adapter.db.transaction() as conn:
            conn.execute(
                "UPDATE words SET word_destination = ?, ipa = ?, word_provenance = ? "
                "WHERE session_zid = ? AND token_order = 1",
                ("new_house", "/haʊs/", "live:intellifiller", session_zid),
            )
            # Concurrent writer also updates row 2 provenance + bumps revision
            conn.execute(
                "UPDATE words SET selected = 1, word_provenance = ? WHERE session_zid = ? AND token_order = 2",
                ("live:google", session_zid),
            )
        with arbiter._lock:
            arbiter._bump_session_revision_locked(session_zid)
        return True

    orig_load = adapter.load_tsv_rows
    load_calls = {"count": 0}

    def reordered_load(path):
        load_calls["count"] += 1
        if load_calls["count"] == 2:
            return ["# reordered"], list(reordered_headers), [list(r) for r in reordered_rows]
        return orig_load(path)

    monkeypatch.setattr(adapter, "enrich_session_intellifiller", fake_enrich_if)
    monkeypatch.setattr(adapter, "load_tsv_rows", reordered_load)

    res = arbiter.reword_session(session_zid=SESSION_ZID, selected_rows=[0], language="de")
    assert res["status"] == "success"
    # Enrichment cache MUST be keyed by "Haus" (recomputed col_lemma=0), NOT "1" (stale col_lemma=2)!
    cached_haus = arbiter.enrichment_queue.get_cached("Haus", "de")
    assert cached_haus is not None and cached_haus.get("WordDestination") == "new_house"
    assert arbiter.enrichment_queue.get_cached("1", "de") is None
    # Post-reconciliation row_provenances MUST reflect both rows cleanly
    assert res["row_provenances"].get(0) == "live:intellifiller"
    assert res["row_provenances"].get(1) == "live:google"


def test_tsv_retry_sentence_preserves_concurrent_save_and_sqlite_retry_skips_stale_extra_fields(
    running_controller, tmp_path, monkeypatch
):
    # --- Part A: TSV sentence retry preserves concurrent save_session edit ---
    tsv_arbiter, results_dir = _make_tsv_arbiter(tmp_path)
    tsv_path = results_dir / f"{SESSION_ZID}.de.tsv"
    txt_path = tsv_path.with_suffix(".txt")
    txt_path.write_text("Das Haus ist alt.", encoding="utf-8")
    init_rows = [
        ["1", "Haus", "Haus", "1", "Das Haus ist alt.", "", "house", "", "", "0"],
        ["2", "Baum", "Baum", "1", "Das Haus ist alt.", "", "tree", "", "", "0"],
    ]
    desk.save_tsv_rows_safely(tsv_path, ["# kardenwort"], list(HEADERS), [list(r) for r in init_rows])
    _seed_arbiter_cache(tsv_arbiter, SESSION_ZID, init_rows, tsv_path=tsv_path)

    entered = threading.Event()
    proceed = threading.Event()

    def slow_text_translate(*args, **kwargs):
        entered.set()
        assert proceed.wait(timeout=5.0)
        return {0: "Дом старый.", "FULL_TEXT": "Дом старый."}

    monkeypatch.setattr(controller, "translate_source_text", slow_text_translate)
    tsv_errors = []

    def run_tsv_retry():
        try:
            tsv_arbiter.retry_session_rows(session_zid=SESSION_ZID, language="de", target_lang="ru")
        except Exception as exc:
            tsv_errors.append(exc)

    t = threading.Thread(target=run_tsv_retry)
    t.start()
    assert entered.wait(timeout=5.0)

    # Concurrent TSV save sets Baum DeskSelected=1 while sentence translation is in flight
    tsv_arbiter.save_session(
        session_zid=SESSION_ZID,
        deltas=[{"row_id": 1, "token_order": 2, "sentence_idx": 1, "column": "DeskSelected", "value": "1"}],
        language="de",
    )
    proceed.set()
    t.join(timeout=5.0)
    assert not tsv_errors, tsv_errors

    _, disk_headers, disk_rows = desk.load_tsv_rows(tsv_path)
    by_lemma = {r[disk_headers.index("WordSource")]: r for r in disk_rows}
    assert by_lemma["Haus"][disk_headers.index("SentenceDestination")] == "Дом старый."
    assert by_lemma["Baum"][disk_headers.index("DeskSelected")] == "1", (
        f"TSV sentence retry overwrote concurrent save_session edit: {disk_rows}"
    )

    # --- Part B: SQLite retry skips stale retry_extra_fields over raced reload ---
    _, server, adapter = running_controller
    arbiter = server.arbiter
    sql_rows = [
        ["1", "Haus", "Haus", "1", "Das Haus.", "", "", "", "", "0"],
    ]
    _seed_sqlite_session(
        adapter,
        SIBLING_ZID,
        sql_rows,
        source_text="Das Haus.",
        sentences=[{
            "session_zid": SIBLING_ZID,
            "sentence_index": 1,
            "sentence_source": "Das Haus.",
            "sentence_destination": "",
            "sentence_destination2": "",
            "text_provenance": "",
        }],
    )
    _seed_arbiter_cache(arbiter, SIBLING_ZID, sql_rows)
    monkeypatch.setattr(controller, "translate_lemmas_fast_path", lambda lemmas, *a, **kw: {lem: "дом" for lem in lemmas})
    monkeypatch.setattr(
        controller,
        "translate_source_text",
        lambda *a, **kw: {0: "Старый перевод.", "FULL_TEXT": "Старый перевод."},
    )

    orig_commit = arbiter._commit_sqlite_retry

    def commit_then_concurrent_retext(*args, **kwargs):
        orig_commit(*args, **kwargs)
        with arbiter._lock:
            arbiter.sessions[SIBLING_ZID]["translated_text"] = "<p>Newer concurrent retext</p>"
            arbiter.sessions[SIBLING_ZID]["text_provenance"] = "live:deepl"
            arbiter._bump_session_revision_locked(SIBLING_ZID)

    monkeypatch.setattr(arbiter, "_commit_sqlite_retry", commit_then_concurrent_retext)
    arbiter.retry_session_rows(session_zid=SIBLING_ZID, language="de", target_lang="ru")
    assert arbiter.sessions[SIBLING_ZID]["translated_text"] == "<p>Newer concurrent retext</p>"
    assert arbiter.sessions[SIBLING_ZID]["text_provenance"] == "live:deepl"


def test_cache_retext_result_guards_session_revisions_on_race(running_controller, monkeypatch):
    _, server, adapter = running_controller
    arbiter = server.arbiter
    init_rows = [
        ["1", "Haus", "Haus", "1", "Das Haus.", "Old.", "house", "", "", "0"],
        ["2", "Baum", "Baum", "1", "Das Haus.", "Old.", "tree", "", "", "0"],
    ]
    _seed_sqlite_session(adapter, SESSION_ZID, init_rows, source_text="Das Haus.")
    _seed_arbiter_cache(arbiter, SESSION_ZID, init_rows)

    orig_persist = arbiter._persist_retext_rows

    def persist_then_race_save(*args, **kwargs):
        out = orig_persist(*args, **kwargs)
        arbiter.save_session(
            session_zid=SESSION_ZID,
            deltas=[{"row_id": 1, "token_order": 2, "sentence_idx": 1, "column": "DeskSelected", "value": "1"}],
            language="de",
        )
        return out

    monkeypatch.setattr(arbiter, "_persist_retext_rows", persist_then_race_save)
    res = arbiter._persist_retext_updates(
        SESSION_ZID,
        {1: "Новый дом."},
        active_text_prov="live:google",
        sentence_map={1: "Новый дом."},
    )
    cached_headers = arbiter.sessions[SESSION_ZID]["headers"]
    cached_rows = arbiter.sessions[SESSION_ZID]["data_rows"]
    by_lemma = {r[cached_headers.index("WordSource")]: r for r in cached_rows}
    assert by_lemma["Baum"][cached_headers.index("DeskSelected")] == "1", (
        f"_cache_retext_result clobbered concurrent save_session edit: {cached_rows}"
    )
    assert res["fingerprint"] == arbiter.sessions[SESSION_ZID]["fingerprint"]


# ---------------------------------------------------------------------------
# 4. Controller enrichment forwards custom roles= into request_batch
# ---------------------------------------------------------------------------

def test_controller_enrichment_forwards_custom_roles_into_request_batch(tmp_path, monkeypatch):
    mapping_path = tmp_path / "custom-anki-mapping.ini"
    mapping_path.write_text(
        "[fields]\n"
        "CustomLemma\n"
        "CustomDest\n"
        "CustomIPA\n"
        "CustomMorph\n"
        "CustomPOS\n"
        "CustomGender\n"
        "CustomSentIdx\n"
        "SentenceSource\n"
        "TokenOrder\n"
        "Quotation\n"
        "DeskSelected\n\n"
        "[desk_columns]\n"
        "CustomLemma = lemma\n"
        "CustomDest = word_translation\n"
        "CustomIPA = ipa\n"
        "CustomMorph = morphology\n"
        "CustomPOS = pos\n"
        "CustomGender = gender\n"
        "CustomSentIdx = sentence_index\n"
        "SentenceSource = sentence\n"
        "Quotation = inflected\n"
        "DeskSelected = selected\n",
        encoding="utf-8",
    )
    db_file = tmp_path / "roles.db"
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    cfg = configparser.ConfigParser(interpolation=None)
    cfg["settings"] = {
        "default_language": "de",
        "default_target_language": "ru",
        "anki_mapping_file": str(mapping_path),
    }
    cfg["storage"] = {"backend": "sqlite", "sqlite_path": str(db_file)}
    cfg["services"] = {"intellifiller_server_url": "http://127.0.0.1:18083"}
    cfg["languages"] = {"de_prompt": "default_de"}
    resolved_paths = {
        "base_dir": str(tmp_path),
        "results_dir": str(results_dir),
        "anki_mapping_file": str(mapping_path),
        "storage_backend": "sqlite",
        "sqlite_db_path": db_file,
    }

    captured_roles = []
    orig_request_batch = enrichment.request_batch

    def spy_request_batch(*args, **kwargs):
        captured_roles.append(kwargs.get("roles"))
        return orig_request_batch(*args, **kwargs)

    monkeypatch.setattr(enrichment, "request_batch", spy_request_batch)

    # Path 1: EnrichmentQueue._execute_enrich_lemma
    eq = controller.EnrichmentQueue(cfg, resolved_paths)
    try:
        # Empty CustomDest must be rejected by enrichment.checked_value because custom roles= was forwarded
        monkeypatch.setattr(
            controller,
            "query_intellifiller_server",
            lambda **kw: {"status": "success", "enriched_rows": [{"row_id": 0, "CustomDest": ""}]},
        )
        with pytest.raises(desk.StructuredError):
            eq._execute_enrich_lemma("Haus", "de")
        assert captured_roles and captured_roles[-1]["word_translation"] == "CustomDest"
        assert captured_roles[-1]["gender"] == "CustomGender"
        assert captured_roles[-1]["sentence_index"] == "CustomSentIdx"

        # Valid CustomDest succeeds
        monkeypatch.setattr(
            controller,
            "query_intellifiller_server",
            lambda **kw: {"status": "success", "enriched_rows": [{"row_id": 0, "CustomDest": "дом", "CustomGender": "n"}]},
        )
        enriched = eq._execute_enrich_lemma("Haus", "de")
        assert enriched["CustomDest"] == "дом"

        # Path 2: SessionArbiter._reword_progressive_sqlite -> _execute_progressive_batch
        arbiter = controller.SessionArbiter(cfg, resolved_paths)
        try:
            adapter = desk.SqliteStorageAdapter(config=cfg, resolved_paths=resolved_paths, db_path=str(db_file))
            custom_headers = [
                "TokenOrder",
                "Quotation",
                "CustomLemma",
                "CustomSentIdx",
                "SentenceSource",
                "CustomDest",
                "CustomIPA",
                "CustomMorph",
                "CustomPOS",
                "CustomGender",
                "DeskSelected",
            ]
            adapter.save_session(
                session_zid=SESSION_ZID,
                slug="custom-roles",
                source_language="de",
                target_language="ru",
                text_mode="single",
                source_raw_text="Das Haus.",
                headers=custom_headers,
                data_rows=[["0", "Haus", "Haus", "1", "Das Haus.", "", "", "", "", "", "0"]],
                sentences=[{
                    "session_zid": SESSION_ZID,
                    "sentence_index": 1,
                    "sentence_source": "Das Haus.",
                    "sentence_destination": "Дом.",
                    "sentence_destination2": "Дом.",
                    "text_provenance": "live:test",
                }],
            )
            mapping = desk.load_anki_mapping(mapping_path)
            restored = adapter.restore_session(SESSION_ZID)
            m_headers, m_rows = controller.reword.restored_manifest_rows(restored)
            m_roles = desk.get_role_fields(mapping, m_headers)
            selection = controller.resolve_reword_request(
                m_rows, m_headers, m_roles, "Das Haus.", cfg, selected_rows=[0],
            )

            # Provider mutating custom sentence_index column MUST be rejected because roles=sql_roles was forwarded
            monkeypatch.setattr(
                desk,
                "query_intellifiller_server",
                lambda **kw: {
                    "status": "success",
                    "enriched_rows": [{"row_id": 0, "CustomDest": "дом", "CustomSentIdx": "999"}],
                },
            )
            captured_roles.clear()
            with pytest.raises(controller.reword.InvalidRewordTarget, match="identity"):
                arbiter._reword_progressive_sqlite(
                    adapter, SESSION_ZID, mapping, selection, "default_de", "de", "ru",
                    "20261210000001", None, arbiter.enrichment_queue,
                )
            assert captured_roles and captured_roles[-1]["sentence_index"] == "CustomSentIdx"
            assert captured_roles[-1]["word_translation"] == "CustomDest"
        finally:
            arbiter.enrichment_queue.shutdown()
    finally:
        eq.shutdown()


# ---------------------------------------------------------------------------
# 5. Path redaction hardening (controller & anki-tts-cli.py)
# ---------------------------------------------------------------------------

def test_controller_and_tts_cli_path_redaction_hardening():
    ctrl_msg = (
        "Failed opening C:/Users/Alice Smith/my secret.db and "
        r"C:\Users\Alice\a b c d e.tsv and /home/alice/my dir/a b c d e.ini "
        "on route=/api/v1/admin/sessions because http/1.1 error"
    )
    ctrl_redacted = controller._redact_unhandled_error(ctrl_msg)
    assert ctrl_redacted == (
        "Failed opening [PATH] and [PATH] and [PATH] "
        "on route=/api/v1/admin/sessions because http/1.1 error"
    )

    mod = _load_cli_module("anki_tts_cli_post_stab_redact")
    for raw in (
        r"C:\Users\Alice\a b c d e.mp3 because http/1.1 error",
        "C:/Users/Alice/a b c d e.mp3 because http/1.1 error",
        "/tmp/user dir/a b c d e.mp3 because http/1.1 error",
    ):
        redacted = mod.redact_text(raw)
        assert redacted == "[REDACTED_PATH] because http/1.1 error", (raw, redacted)


# ---------------------------------------------------------------------------
# 6. Atomic non-hardlink backup visibility & single purge_expired_views
# ---------------------------------------------------------------------------

def test_fallback_backup_never_exposes_zero_byte_target_under_concurrency(tmp_path, monkeypatch):
    db_path = tmp_path / "concurrent_fallback.db"
    db = KardenwortDB(db_path=db_path)
    with db.get_connection() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS _migrations (filename TEXT PRIMARY KEY, applied_at TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS sessions (zid TEXT PRIMARY KEY, slug TEXT)")
        conn.execute("INSERT OR REPLACE INTO sessions(zid, slug) VALUES ('z1', 's1')")

    target = db_path.with_name(db_path.name + ".before-preferences.sqlite")
    monkeypatch.setattr(
        state_backup.os,
        "link",
        lambda s, d: (_ for _ in ()).throw(OSError(errno.EXDEV, "cross-device")),
    )

    barrier = threading.Barrier(2, timeout=5.0)
    orig_prepare = state_backup._prepare_fallback_temp
    observed_sizes = []

    def synced_prepare(staging, dst):
        temp = orig_prepare(staging, dst)
        if dst.exists():
            observed_sizes.append(dst.stat().st_size)
        barrier.wait()
        return temp

    monkeypatch.setattr(state_backup, "_prepare_fallback_temp", synced_prepare)

    results = []
    errors = []

    def worker():
        try:
            results.append(state_backup.backup_preference_migration(db, state_backup.MIGRATION))
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert not errors, errors
    assert results == [target, target]
    assert target.is_file() and target.stat().st_size > 0
    assert all(sz > 0 for sz in observed_sizes), f"Observed 0-byte backup during copy: {observed_sizes}"
    assert not target.with_name(target.name + ".lock").exists()
    assert not list(tmp_path.glob("*.tmp"))


def test_client_view_set_and_import_browser_purge_expired_views_once(running_controller, monkeypatch):
    _, server, adapter = running_controller
    _seed_sqlite_session(
        adapter,
        SESSION_ZID,
        [["0", "Haus", "Haus", "1", "Das Haus ist alt.", "house", "house", "", "", "0"]],
    )
    calls = []
    orig_purge = client_views.purge_expired_views

    def spy_purge(*args, **kwargs):
        calls.append(1)
        return orig_purge(*args, **kwargs)

    monkeypatch.setattr(client_views, "purge_expired_views", spy_purge)

    # 1. ClientViewAdapter.set executes purge_expired_views strictly once
    view_adapter = client_views.ClientViewAdapter(adapter.db)
    view_adapter.set(SESSION_ZID, "a" * 32, 1, [{"sentence_idx": 1, "token_order": 0}])
    assert len(calls) == 1, f"Expected single purge_expired_views in set(), got {len(calls)}"

    # 2. state_http.import_browser with view executes purge_expired_views strictly once
    calls.clear()
    state_http.import_browser(
        server,
        {
            "client_id": "b" * 32,
            "session_zid": SESSION_ZID,
            "preferences": {},
            "revisions": {},
            "view": {
                "active_card": 1,
                "active_tokens": [{"sentence_idx": 1, "token_order": 0}],
                "expected_revision": 0,
            },
        },
    )
    assert len(calls) == 1, f"Expected single purge_expired_views in import_browser(), got {len(calls)}"


# ---------------------------------------------------------------------------
# 7. execute_owned(..., synthesize=False) omits 'deprecated' field
# ---------------------------------------------------------------------------

def test_execute_owned_host_play_omits_deprecated_field(tmp_path):
    script = tmp_path / "noop_play.py"
    script.write_text("import sys; sys.exit(0)\n", encoding="utf-8")
    s1, s2 = socket.socketpair()
    try:
        payload = audio_rt.execute_owned(
            sys.executable,
            str(script),
            "Hallo",
            "de",
            str(tmp_path),
            5.0,
            s1,
            controller.WindowsJobObject,
            synthesize=False,
        )
    finally:
        s1.close()
        s2.close()

    assert payload == {
        "ok": True,
        "status": "completed",
        "playback_confirmed": False,
        "text": "Hallo",
        "language": "de",
    }
    assert "deprecated" not in payload


# ---------------------------------------------------------------------------
# 8. anki-tts-cli.py hardening & AST CC <= 7 across all touched helpers
# ---------------------------------------------------------------------------

def test_anki_tts_cli_deepcopy_lang_map_fallback_runtime_error_and_bounded_workers(tmp_path, monkeypatch):
    mod = _load_cli_module("anki_tts_cli_post_stab_hardening")

    # (a) load_local_config & _init_local_config deep-copy 'overrides'
    mod.LOCAL_CONFIG_PATH = str(tmp_path / "missing_local_config.json")
    c1 = mod.load_local_config()
    c1["overrides"]["tts_engine"] = "MutatedEngine"
    c2 = mod.load_local_config()
    assert c2["overrides"] == {}
    assert mod._DEFAULT_LOCAL_CONFIG["overrides"] == {}

    bad_local = tmp_path / "bad_local.json"
    bad_local.write_text("{corrupt", encoding="utf-8")
    mod.LOCAL_CONFIG_PATH = str(bad_local)
    c3 = mod._init_local_config()
    c3["overrides"]["x"] = "y"
    assert mod._DEFAULT_LOCAL_CONFIG["overrides"] == {}

    # (b) audio_dictionary_lang_map: null / non-dict raises ValueError (never TypeError)
    for bad_map in (None, [], "de", 123):
        with pytest.raises(ValueError, match="audio_dictionary_lang_map"):
            mod._resolve_audio_dict_folder("de", bad_map)
        with pytest.raises(ValueError, match="audio_dictionary_lang_map"):
            mod.find_in_audio_dictionary(
                "Haus",
                "de",
                {
                    "audio_dictionary_enabled": True,
                    "audio_dictionary_path": str(tmp_path),
                    "audio_dictionary_lang_map": bad_map,
                },
            )

    # (c) _stream_gtts_fallback raises RuntimeError (never MemoryError) on empty bytes
    class _EmptyWriteToFp:
        def write_to_fp(self, fp):
            pass

    class _EmptySave:
        def save(self, path):
            Path(path).write_bytes(b"")

    for stub in (_EmptyWriteToFp(), _EmptySave()):
        with pytest.raises(RuntimeError, match="empty"):
            mod._stream_gtts_fallback(stub, time.monotonic() + 5.0, threading.Event())

    # Oversized fallback still raises MemoryError
    class _HugeSave:
        def save(self, path):
            Path(path).write_bytes(b"x" * (mod.MAX_AUDIO_BYTES + 1))

    with pytest.raises(MemoryError):
        mod._stream_gtts_fallback(_HugeSave(), time.monotonic() + 5.0, threading.Event())

    # (d) Hung gTTS workers stay strictly bounded by MAX_GTTS_WORKERS
    unblock = threading.Event()
    live_lock = threading.Lock()
    live_workers = {"current": 0, "peak": 0}

    class _HungStub:
        def __init__(self, *args, **kwargs):
            pass

        def write_to_fp(self, fp):
            with live_lock:
                live_workers["current"] += 1
                live_workers["peak"] = max(live_workers["peak"], live_workers["current"])
            try:
                unblock.wait(timeout=5.0)
            finally:
                with live_lock:
                    live_workers["current"] -= 1
            fp.write(SILENCE_MP3)

    monkeypatch.setattr(mod, "gTTS", _HungStub)
    try:
        for _ in range(mod.MAX_GTTS_WORKERS):
            with pytest.raises(TimeoutError):
                mod._synthesize_gtts_bytes_bounded("Haus", "de", 0.05)
        for _ in range(3):
            with pytest.raises(RuntimeError, match="worker ceiling"):
                mod._synthesize_gtts_bytes_bounded("Haus", "de", 0.05)
        assert live_workers["peak"] <= mod.MAX_GTTS_WORKERS
        assert mod._GTTS_ACTIVE_WORKERS == mod.MAX_GTTS_WORKERS
    finally:
        unblock.set()

    assert _wait_until(lambda: mod._GTTS_ACTIVE_WORKERS == 0 and live_workers["current"] == 0, timeout=5.0)


def test_post_stabilization_modified_and_new_helpers_meet_cc_ceiling():
    # 1. kardenwort_delivery.py (all functions)
    deliv_tree = ast.parse((ROOT / "kardenwort_delivery.py").read_text(encoding="utf-8"))
    deliv_cc = {node.name: complexity(node) for node in functions(deliv_tree)}
    assert {"normalize_loopback_connect_host", "_build_stage_request", "deliver_stage"} <= set(deliv_cc)
    assert max(deliv_cc.values()) <= 7, deliv_cc

    # 2. kardenwort_state_backup.py (all functions)
    bak_tree = ast.parse((ROOT / "kardenwort_state_backup.py").read_text(encoding="utf-8"))
    bak_cc = {node.name: complexity(node) for node in functions(bak_tree)}
    assert {"_prepare_fallback_temp", "_is_stale_lock", "_try_acquire_lock_once",
            "_fallback_commit_lock", "_promote_without_overwrite", "_commit_fallback_exclusive"} <= set(bak_cc)
    assert max(bak_cc.values()) <= 7, bak_cc

    # 3. anki-tts-cli.py decomposed targets & new helpers
    cli_tree = ast.parse(CLI_PATH.read_text(encoding="utf-8"))
    cli_targets = {
        "load_local_config",
        "_init_local_config",
        "_resolve_audio_dict_folder",
        "_is_valid_audio_dict_candidate",
        "_collect_audio_dict_candidates",
        "_select_audio_dict_candidate",
        "find_in_audio_dictionary",
        "_save_gtts_to_bytes",
        "_stream_gtts_fallback",
        "_run_gtts_worker",
        "_start_gtts_worker_thread",
        "_fence_timed_out_gtts_worker",
        "_unwrap_gtts_worker_result",
        "_synthesize_gtts_bytes_bounded",
    }
    cli_cc = {node.name: complexity(node) for node in functions(cli_tree) if node.name in cli_targets}
    assert set(cli_cc) == cli_targets, sorted(cli_targets - set(cli_cc))
    assert max(cli_cc.values()) <= 7, cli_cc

    # 4. New controller helpers
    ctrl_tree = ast.parse((ROOT / "kardenwort_controller.py").read_text(encoding="utf-8"))
    ctrl_targets = {
        "_configured_goldendict_host",
        "_bound_server_host",
        "_reconcile_raced_tsv_cache",
        "_tsv_or_noop_gate",
        "_current_session_revision",
        "_retext_extra_fields",
        "_retext_cache_inputs",
        "_cache_retext_result",
        "_word_provenance_value",
        "_restored_row_provenances",
        "_reload_sqlite_session_rows",
        "_reload_tsv_session_rows",
        "_apply_session_extra_fields_locked",
        "_store_session_cache_if_revision",
        "_is_evicted_session_deleted",
        "_next_raced_provenances",
        "_cache_publish_result",
        "_publish_revision_guarded_cache",
        "_tsv_row_lemma_key",
        "_index_tsv_classification_rows",
        "_resolve_classification_row_idx",
        "_merge_reword_classification_tsv_locked",
        "_reword_lemma_col",
        "_merge_retry_sentences_tsv_locked",
    }
    ctrl_cc = {node.name: complexity(node) for node in functions(ctrl_tree) if node.name in ctrl_targets}
    assert set(ctrl_cc) == ctrl_targets, sorted(ctrl_targets - set(ctrl_cc))
    assert max(ctrl_cc.values()) <= 7, ctrl_cc
