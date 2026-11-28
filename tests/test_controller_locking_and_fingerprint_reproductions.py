"""Phase 1 reproductions for CTRL-C1 (lock-order inversion + duplicate SSE emission)
and CTRL-C2 (frequency-sorted vs unsorted canonical SQLite fingerprint mismatch).
"""
import json
import queue
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

import kardenwort_desk as desk
import kardenwort_progressive_completion as progressive
from kardenwort_events import EventDispatcher
from tests.controller_test_support import (
    DeterministicTranslationHandler,
    controller_lifetime,
    translation_service,
)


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


def _http_json(url, path, *, method="GET", body=None, token=TOKEN):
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
        return resp.status, json.loads(raw) if raw else {}


def _drain_queue(q):
    items = []
    while True:
        try:
            items.append(q.get_nowait())
        except queue.Empty:
            return items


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


def _configure_frequency_index(tmp_path: Path, config, paths):
    """Rank 'Haus' (0) strictly before 'Zebra' (1) so frequency sorting reorders [Zebra, Haus]."""
    freq_file = tmp_path / "de_freq.txt"
    freq_file.write_text("Haus\nZebra\n", encoding="utf-8")
    paths["kardenwort_workspace"] = tmp_path
    if not config.has_section("languages"):
        config.add_section("languages")
    config.set("languages", "de_lemma_index", "de_freq.txt")
    return freq_file


def _seed_two_word_sqlite_session(adapter, tmp_path: Path, zid: str, *, word_dests=("зебра", "дом")):
    rows = [
        ["0", "Zebra", "Zebra", word_dests[0], "", "", "1", "Zebra und Haus.", "Зебра и дом.", "0"],
        ["1", "Haus", "Haus", word_dests[1], "", "", "1", "Zebra und Haus.", "Зебра и дом.", "0"],
    ]
    adapter.save_session(
        session_zid=zid,
        slug=f"ctrl-repro-{zid}",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Zebra und Haus.",
        headers=list(HEADERS),
        data_rows=rows,
        comments=[],
        working_tsv_path=tmp_path / f"{zid}.de.tsv",
        row_provenances={0: "live:google", 1: "live:google"},
        sentences=[{
            "sentence_index": 1,
            "sentence_source": "Zebra und Haus.",
            "sentence_destination": "Зебра и дом.",
            "text_provenance": "live:google",
        }],
    )
    return adapter.restore_session(zid)


def test_ctrl_c1_completion_obeys_lock_order_and_emits_single_sse_event(tmp_path, monkeypatch):
    """CTRL-C1: Completion publication must never open SQLite connections while
    EnrichmentQueue._lock or arbiter._lock is held, and must emit exactly 1 canonical SSE event.
    """
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator, backend="sqlite") as (_url, server):
            mapping_file = _configure_mapping(tmp_path, server.config, server.resolved_paths)
            arbiter = server.arbiter
            adapter = desk.SqliteStorageAdapter(server.config, server.resolved_paths)
            arbiter.storage_adapter = adapter
            zid = "20261128080001"
            restored = _seed_two_word_sqlite_session(adapter, tmp_path, zid)

            mapping = desk.load_anki_mapping(mapping_file)
            headers = list(restored["headers"])
            rows = [list(r) for r in restored["data_rows"]]
            roles = desk.get_role_fields(mapping, headers)

            violations = []
            real_get_connection = adapter.db.get_connection

            def guarded_get_connection(*args, **kwargs):
                queue_held = arbiter.enrichment_queue._lock.locked()
                arbiter_held = arbiter._lock.locked()
                if queue_held or arbiter_held:
                    violations.append((queue_held, arbiter_held, kwargs.get("read_only")))
                return real_get_connection(*args, **kwargs)

            monkeypatch.setattr(adapter.db, "get_connection", guarded_get_connection)

            dispatcher = EventDispatcher.get_instance()
            sub = dispatcher.register(zid)
            try:
                with arbiter.enrichment_queue._lock:
                    arbiter.enrichment_queue._progressive_generations[zid] = 1
                arbiter.enrichment_queue._publish_progressive_final_state(
                    arbiter=arbiter,
                    storage_adapter=adapter,
                    session_zid=zid,
                    is_sqlite=True,
                    tsv_path=zid,
                    sess_lang="de",
                    headers=headers,
                    data_rows=rows,
                    role_fields=roles,
                    mapping=mapping,
                    active_text_prov="live:google",
                    worker_error=None,
                    eff_trace_id=f"{zid}:trace",
                    sess_row_provs={},
                    generation=1,
                )
                events = _drain_queue(sub)
            finally:
                dispatcher.unregister(zid, sub)

            assert violations == [], (
                f"SQLite get_connection opened while Python locks were held "
                f"(queue_held, arbiter_held, read_only): {violations}"
            )
            assert len(events) == 1, f"Expected exactly 1 canonical SSE event on completion, got {len(events)}: {events}"
            assert events[0].get("type") == "update"
            assert events[0].get("stage") == "finished"
            assert events[0].get("fingerprint")


def test_ctrl_c1_retext_and_reword_emit_single_canonical_sse_event(tmp_path):
    """CTRL-C1: retext_session and reword_session in SQLite mode must emit exactly 1 canonical
    SSE event each (no duplicate stage='finished' emission from write_update_js).
    """
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator, backend="sqlite") as (_url, server):
            _configure_mapping(tmp_path, server.config, server.resolved_paths)
            server.config.set("pipeline", "lemma_reprocess_provider", "google")
            server.config.set("pipeline", "text_reprocess_provider", "google")
            arbiter = server.arbiter
            adapter = desk.SqliteStorageAdapter(server.config, server.resolved_paths)
            arbiter.storage_adapter = adapter
            zid = "20261128080002"
            _seed_two_word_sqlite_session(adapter, tmp_path, zid)

            dispatcher = EventDispatcher.get_instance()
            sub = dispatcher.register(zid)
            try:
                retext_res = arbiter.retext_session(zid, language="de")
                assert retext_res["status"] == "success"
                retext_events = _drain_queue(sub)
                assert len(retext_events) == 1, (
                    f"Expected 1 SSE event from retext_session, got {len(retext_events)}: {retext_events}"
                )
                assert retext_events[0].get("type") == "update"
                assert retext_events[0].get("stage") == "translated_text"
                assert retext_events[0].get("fingerprint") == retext_res["fingerprint"]

                reword_res = arbiter.reword_session(zid, selected_rows=[0], language="de")
                assert reword_res["status"] == "success"
                reword_events = _drain_queue(sub)
                assert len(reword_events) == 1, (
                    f"Expected 1 SSE event from reword_session, got {len(reword_events)}: {reword_events}"
                )
                assert reword_events[0].get("type") == "update"
                assert reword_events[0].get("stage") == "enrichment"
                assert reword_events[0].get("fingerprint") == reword_res["fingerprint"]
            finally:
                dispatcher.unregister(zid, sub)


def test_ctrl_c1_progressive_stage_emitters_emit_single_sse_event(tmp_path):
    """CTRL-C1: Progressive translated_text and translated stage emitters in SQLite mode
    must each emit exactly 1 canonical SSE event.
    """
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator, backend="sqlite") as (_url, server):
            mapping_file = _configure_mapping(tmp_path, server.config, server.resolved_paths)
            arbiter = server.arbiter
            adapter = desk.SqliteStorageAdapter(server.config, server.resolved_paths)
            arbiter.storage_adapter = adapter
            zid = "20261128080003"
            restored = _seed_two_word_sqlite_session(adapter, tmp_path, zid)

            mapping = desk.load_anki_mapping(mapping_file)
            headers = list(restored["headers"])
            rows = [list(r) for r in restored["data_rows"]]
            roles = desk.get_role_fields(mapping, headers)

            dispatcher = EventDispatcher.get_instance()
            sub = dispatcher.register(zid)
            try:
                with arbiter.enrichment_queue._lock:
                    arbiter.enrichment_queue._progressive_generations[zid] = 1

                arbiter.enrichment_queue._emit_translated_text_stage(
                    arbiter, adapter, zid, zid, rows, headers, roles, "de",
                    f"{zid}:trace", desk.compute_content_fingerprint(rows),
                    "Зебра и дом.", restored["sentences"], None, "google", "live:google",
                )
                text_stage_events = _drain_queue(sub)
                assert len(text_stage_events) == 1, (
                    f"Expected 1 SSE event from _emit_translated_text_stage, got {len(text_stage_events)}: {text_stage_events}"
                )
                assert text_stage_events[0].get("type") == "update"
                assert text_stage_events[0].get("stage") == "translated_text"

                arbiter.enrichment_queue._emit_translated_stage(
                    arbiter, adapter, zid, zid, rows, headers, roles, "de",
                    f"{zid}:trace", {0: "live:google", 1: "live:google"},
                    {("1", "0"): "live:google", ("1", "1"): "live:google"},
                    "live:google", "google", None, 1,
                )
                lemma_stage_events = _drain_queue(sub)
                assert len(lemma_stage_events) == 1, (
                    f"Expected 1 SSE event from _emit_translated_stage, got {len(lemma_stage_events)}: {lemma_stage_events}"
                )
                assert lemma_stage_events[0].get("type") == "update"
                assert lemma_stage_events[0].get("stage") == "translated"
            finally:
                dispatcher.unregister(zid, sub)


@pytest.mark.parametrize("source", ["completion", "reword", "retry", "committed_recovery"])
def test_ctrl_c2_frequency_sorted_fingerprints_accepted_by_session_save(tmp_path, source):
    """CTRL-C2: Fingerprints emitted by completion, reword, retry, and committed recovery on
    a frequency-sorted SQLite session must match edit_save_projection and save with HTTP 200.
    """
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator, backend="sqlite") as (url, server):
            mapping_file = _configure_mapping(tmp_path, server.config, server.resolved_paths)
            _configure_frequency_index(tmp_path, server.config, server.resolved_paths)
            server.config.set("pipeline", "lemma_reprocess_provider", "google")
            arbiter = server.arbiter
            adapter = desk.SqliteStorageAdapter(server.config, server.resolved_paths)
            arbiter.storage_adapter = adapter

            zid = f"202611280801{['completion', 'reword', 'retry', 'committed_recovery'].index(source):02d}"
            word_dests = ("", "дом") if source == "retry" else ("зебра", "дом")
            restored = _seed_two_word_sqlite_session(adapter, tmp_path, zid, word_dests=word_dests)

            mapping = desk.load_anki_mapping(mapping_file)
            headers = list(restored["headers"])
            rows = [list(r) for r in restored["data_rows"]]
            roles = desk.get_role_fields(mapping, headers)

            # Confirm preconditions: frequency sort actually reorders [Zebra, Haus] -> [Haus, Zebra].
            sorted_rows = desk.sort_session_data_rows(
                rows, headers, "de", server.config, server.resolved_paths, role_fields=roles
            )
            col_lemma = headers.index("WordSource")
            assert [r[col_lemma] for r in rows] == ["Zebra", "Haus"]
            assert [r[col_lemma] for r in sorted_rows] == ["Haus", "Zebra"]

            if source == "completion":
                request = progressive.CompletionRequest(
                    zid, "de", True, zid, mapping, headers, rows, roles,
                    "live:google", None, f"{zid}:trace", {}, 1,
                )
                snapshot = arbiter.enrichment_queue._completion_snapshot(arbiter, adapter, request)
                published_fp = snapshot.event["fingerprint"]
            elif source == "reword":
                res = arbiter.reword_session(zid, selected_rows=[0], language="de")
                published_fp = res["fingerprint"]
            elif source == "retry":
                res = arbiter.retry_session_rows(zid, language="de")
                published_fp = res["fingerprint"]
            else:
                with arbiter._lock:
                    arbiter.sessions[zid] = {
                        "session_zid": zid,
                        "language": "de",
                        "headers": list(headers),
                        "data_rows": [list(r) for r in sorted_rows],
                        "role_fields": dict(roles),
                    }
                status, body = _http_json(url, f"/session/status?zid={zid}&committed=1")
                assert status == 200, body
                published_fp = body.get("data", body)["fingerprint"]

            save_status, save_body = _http_json(
                url,
                "/session/save",
                method="POST",
                body={
                    "session_zid": zid,
                    "language": "de",
                    "fingerprint": published_fp,
                    "deltas": [{
                        "row_id": 0,
                        "sentence_idx": 1,
                        "token_order": 0,
                        "column": "WordDestination",
                        "value": "обновлено",
                    }],
                },
            )
            assert save_status == 200, (
                f"CTRL-C2 mismatch for {source}: POST /session/save rejected published fingerprint "
                f"{published_fp!r} with HTTP {save_status}: {save_body}"
            )
            assert save_body.get("data", save_body).get("status") == "success"
