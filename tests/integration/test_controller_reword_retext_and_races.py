"""Canonical integration & property suite for HTTP Re-word, Re-text, IPv6 delivery, and SessionArbiter races.

Covers UC-04, UC-05, and UC-06 over real loopback HTTP controllers, real isolated SQLite & TSV storage,
and loopback Digital Twins (`tests/fixtures/sidecar_twins.py`), including Seeded Property Test #3
(SessionArbiter Race & Save-Receipt Invariant).
"""
from __future__ import annotations

from contextlib import contextmanager
import configparser
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import queue
import random
import re
import socket
import subprocess
import threading
import time
from typing import Any, Iterator
import urllib.error
import urllib.request

import pytest

import kardenwort_alignment as alignment
from kardenwort_controller import ControllerRequestHandler, ProcessSupervisor, SessionArbiter, _controller_runtime
from kardenwort_controller_lifetime import ControllerHTTPServer
import kardenwort_delivery as delivery
import kardenwort_desk as desk
from kardenwort_desk import ErrorCode, StructuredError
import kardenwort_events as events
from kardenwort_save_receipts import SaveReceipt
from kardenwort_state_runtime import refresh_preferences
import kardenwort_unresolved_work as unresolved
from tests.browser_test_server import create_browser_test_server
from tests.fixtures.sidecar_twins import (
    IntelliFillerTwin,
    TranslationTwin,
    intellifiller_twin,
    translation_twin,
)


ROOT_DIR = Path(__file__).resolve().parents[2]
TOKEN = "phase3-reword-secret-token"
ZID = "20261214140001"
SIBLING_ZID = "20261214140002"

REWORD_MAPPING = (
    "[fields]\n"
    "TokenOrder\n"
    "Quotation\n"
    "WordSource\n"
    "WordDestination\n"
    "SentenceSourceIndex\n"
    "SentenceSource\n"
    "SentenceDestination\n"
    "WordSourceIPA\n"
    "WordSourceMorphologyAI\n"
    "DeskSelected\n\n"
    "[desk_columns]\n"
    "Quotation=quotation\n"
    "WordSource=lemma\n"
    "WordDestination=word_translation\n"
    "SentenceSourceIndex=sentence_index\n"
    "SentenceSource=sentence_source\n"
    "SentenceDestination=sentence_destination\n"
    "WordSourceIPA=ipa\n"
    "WordSourceMorphologyAI=morphology\n"
    "DeskSelected=selected\n\n"
    "[desk_editable]\n"
    "editable_columns=WordSource,WordDestination,DeskSelected\n"
)

HEADERS = [
    "TokenOrder",
    "Quotation",
    "WordSource",
    "WordDestination",
    "SentenceSourceIndex",
    "SentenceSource",
    "SentenceDestination",
    "WordSourceIPA",
    "WordSourceMorphologyAI",
    "DeskSelected",
]

BASE_ROWS = [
    ["0", "Haus", "Haus", "house", "1", "Haus.", "Old one.", "/haus/", "noun", "0"],
    ["0", "Baum", "Baum", "tree", "2", "Baum.", "Old two.", "/baum/", "noun", "0"],
]


class _Http10Handler(ControllerRequestHandler):
    protocol_version = "HTTP/1.0"


def _drain(channel: queue.Queue[Any]) -> list[Any]:
    out: list[Any] = []
    while True:
        try:
            out.append(channel.get_nowait())
        except queue.Empty:
            return out


def _post_json(
    port: int,
    path: str,
    body: dict[str, Any],
    *,
    token: str = TOKEN,
) -> tuple[int, dict[str, Any]]:
    conn = HTTPConnection("127.0.0.1", port, timeout=10.0)
    try:
        conn.request(
            "POST",
            path,
            body=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-API-Token": token},
        )
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        return resp.status, json.loads(raw)
    finally:
        conn.close()


def _get_json(port: int, path: str, *, token: str = TOKEN) -> tuple[int, dict[str, Any]]:
    conn = HTTPConnection("127.0.0.1", port, timeout=10.0)
    try:
        conn.request("GET", path, headers={"X-API-Token": token})
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        return resp.status, json.loads(raw)
    finally:
        conn.close()


class _RewordEnv:
    """Self-contained loopback controller + SQLite/TSV storage + Digital Twins."""

    def __init__(
        self,
        owner: Path,
        *,
        backend: str,
        provider: str,
        server: Any,
        adapter: Any,
        trans_twin: TranslationTwin,
        ai_twin: IntelliFillerTwin,
    ) -> None:
        self.owner = owner
        self.backend = backend
        self.provider = provider
        self.server = server
        self.port = server.server_port
        self.config = server.config
        self.paths = server.resolved_paths
        self.arbiter = server.arbiter
        self.adapter = adapter
        self.trans_twin = trans_twin
        self.ai_twin = ai_twin
        self.zids: list[str] = []
        self._subs: list[tuple[str, queue.Queue[Any]]] = []

    def tsv_path(self, zid: str) -> Path:
        return self.owner / f"{zid}.de.tsv"

    def seed(
        self,
        zid: str,
        rows: list[list[str]],
        *,
        text: str = "Haus.\nBaum.",
        language: str = "de",
        target_language: str = "ru",
        text_mode: str = "multi",
    ) -> None:
        copied = [list(r) for r in rows]
        sents_by_idx: dict[int, dict[str, Any]] = {}
        for r in copied:
            s_idx = int(r[4])
            if s_idx not in sents_by_idx:
                sents_by_idx[s_idx] = {
                    "session_zid": zid,
                    "sentence_index": s_idx,
                    "sentence_source": r[5],
                    "sentence_destination": r[6],
                    "sentence_destination2": r[6],
                }
        sentences = [sents_by_idx[idx] for idx in sorted(sents_by_idx)]
        working = self.tsv_path(zid)
        self.adapter.save_session(
            session_zid=zid,
            slug=f"sess-{zid}",
            source_language=language,
            target_language=target_language,
            text_mode=text_mode,
            source_raw_text=text,
            headers=list(HEADERS),
            data_rows=copied,
            comments=[],
            working_tsv_path=working,
            row_provenances={idx: "fixture:initial" for idx in range(len(copied))},
            sentences=sentences,
        )
        if self.backend == "tsv":
            working.with_suffix(".txt").write_text(text, encoding="utf-8")
        comments, cached_headers, cached_rows = self.adapter.load_tsv_rows(working)
        mapping = desk.load_anki_mapping(self.paths["anki_mapping_file"])
        with self.arbiter._lock:
            self.arbiter.sessions[zid] = {
                "session_zid": zid,
                "language": language,
                "target_lang": target_language,
                "text": text,
                "text_mode": text_mode,
                "headers": cached_headers,
                "data_rows": cached_rows,
                "comments": comments,
                "tsv_path": str(working),
                "role_fields": desk.get_role_fields(mapping, cached_headers),
                "row_provenances": {idx: "fixture:initial" for idx in range(len(copied))},
                "lock": threading.RLock(),
            }
            self.arbiter._bump_session_revision_locked(zid)
        if zid not in self.zids:
            self.zids.append(zid)

    def values(self, zid: str = ZID) -> dict[tuple[int, int], str]:
        _, headers, rows = self.adapter.load_tsv_rows(self.tsv_path(zid))
        s_col = headers.index("SentenceSourceIndex")
        t_col = headers.index("TokenOrder")
        d_col = headers.index("WordDestination")
        return {(int(r[s_col]), int(r[t_col])): r[d_col] for r in rows}

    def snapshot(self) -> Any:
        if self.backend == "sqlite":
            return {zid: self.adapter.db.get_session_bundle(zid) for zid in self.zids}
        return {p.name: p.read_bytes() for p in sorted(self.owner.glob("*.tsv"))}

    def visual_idx(self, word: str, text: str = "Haus.\nBaum.") -> int:
        tokens = desk.tok.build_word_list_internal(text, keep_spaces=True)
        return next(int(t["visual_idx"]) for t in tokens if t.get("text") == word)

    def target_payload(self, shape: str = "complete", **overrides: Any) -> dict[str, Any]:
        if shape == "visual":
            targets: Any = [{"visual_idx": self.visual_idx("Haus"), "sentence_idx": 1}]
        elif shape == "complete":
            targets = [{"sentence_idx": 1, "token_order": 0}]
        elif shape == "legacy":
            targets = None
        else:
            raise AssertionError(f"Unknown target shape: {shape}")
        body: dict[str, Any] = {
            "session_zid": ZID,
            "language": "de",
            "row_ids": [0],
            "target_coordinates": targets,
        }
        body.update(overrides)
        return body

    def subscribe(self, zid: str) -> queue.Queue[Any]:
        ch = self.arbiter.register_subscriber(zid)
        self._subs.append((zid, ch))
        return ch

    def cleanup_subscribers(self) -> None:
        for zid, ch in self._subs:
            self.arbiter.unregister_subscriber(zid, ch)
        self._subs.clear()


@contextmanager
def _reword_world(
    tmp_path: Path,
    *,
    backend: str = "sqlite",
    provider: str = "google",
    failover_strategy: str = "strict",
    text_chain: str = "google, deepl",
    lemma_chain: str = "google, deepl",
    ai_enrich_fn: Any = None,
    ai_gated: bool = False,
    mapping_text: str | None = None,
    seed_default: bool = True,
) -> Iterator[_RewordEnv]:
    owner = tmp_path / f"world_{backend}_{provider}"
    owner.mkdir(parents=True, exist_ok=True)
    mapping = owner / "anki-mapping.ini"
    mapping.write_text(mapping_text if mapping_text is not None else REWORD_MAPPING, encoding="utf-8")
    deepl_settings = owner / "deepl-settings.ini"
    deepl_secrets = owner / "deepl-secrets.ini"
    deepl_settings.write_text("[Security]\nSecretsPath=deepl-secrets.ini\n", encoding="utf-8")
    deepl_secrets.write_text("[DeepL]\nKey=dGVzdC1rZXk=\n", encoding="utf-8")

    with (
        translation_twin(semicolon_split=True) as trans_twin,
        intellifiller_twin(enrich_fn=ai_enrich_fn, gated=ai_gated) as ai_twin,
    ):
        db_path = owner / "reword.db"
        cfg = configparser.ConfigParser(interpolation=None)
        cfg.read_dict(
            {
                "storage": {
                    "backend": backend,
                    "sqlite_db_path": str(db_path),
                },
                "settings": {
                    "default_language": "de",
                    "default_target_language": "ru",
                    "anki_mapping_file": str(mapping),
                },
                "pipeline": {
                    "text_provider_chain": text_chain,
                    "lemma_provider_chain": lemma_chain,
                    "text_base_provider": "google",
                    "lemma_base_provider": "google",
                    "text_reprocess_provider": "google",
                    "lemma_reprocess_provider": provider,
                    "failover_strategy": failover_strategy,
                    "fast_connectivity_check_ips": "",
                    "progressive_text_translation": "false",
                    "provider_call_timeout": "5.0",
                },
                "languages": {"de_prompt": "de_default", "en_prompt": "en_default"},
                "classification": {"enabled": "false"},
                "wordfill": {"enabled": "false"},
                "sentences_mode": {"delivery_mode": "container"},
                "triggers": {
                    "run_text_translation": "manual",
                    "run_lemma_base_translation": "manual",
                    "run_lemma_enrichment": "manual",
                },
                "services": {
                    "translation_server_url": trans_twin.url,
                    "intellifiller_server_url": ai_twin.url,
                    "spacy_server_url": "",
                },
                "environment": {
                    "kardenwort_workspace": str(owner),
                    "deepl_settings_file": str(deepl_settings),
                },
                "timeouts": {"translation_timeout": "5", "intellifiller_timeout": "5"},
                "server": {"api_key": TOKEN, "update_delivery": "controller"},
            }
        )
        paths: dict[str, Any] = {
            "sqlite_db_path": db_path,
            "storage_backend": backend,
            "results_dir": owner,
            "generated_results_dir": owner,
            "base_dir": owner,
            "anki_mapping_file": mapping,
            "kardenwort_workspace": owner,
            "deepl_settings_file": deepl_settings,
        }
        adapter_cls = desk.SqliteStorageAdapter if backend == "sqlite" else desk.TsvStorageAdapter
        adapter = adapter_cls(cfg, paths)
        with _controller_runtime(create_browser_test_server(_Http10Handler)) as server:
            cfg.set("server", "port", str(server.server_port))
            cfg.set("server", "controller_port", str(server.server_port))
            server.config = cfg
            server.resolved_paths = paths
            server.goldendict = {"run_intellifiller": False, "server_api_key": TOKEN}
            server.api_key = TOKEN
            server.seq_counter = 0
            server.seq_lock = threading.Lock()
            server.start_time = time.time()
            server.arbiter = SessionArbiter(cfg, paths, wordfill_cfg={"enabled": False})
            server.arbiter.storage_adapter = adapter
            server.arbiter.goldendict = server.goldendict
            server.supervisor = ProcessSupervisor(cfg, paths, enabled=False)
            server.wordfill = {"enabled": False}
            if backend == "sqlite":
                refresh_preferences(cfg, paths)
            server.ui_cfg = desk.resolve_ui_config(cfg)
            server.start()

            env = _RewordEnv(
                owner,
                backend=backend,
                provider=provider,
                server=server,
                adapter=adapter,
                trans_twin=trans_twin,
                ai_twin=ai_twin,
            )
            if seed_default:
                env.seed(ZID, BASE_ROWS)
            try:
                yield env
            finally:
                env.cleanup_subscribers()


# =============================================================================
# 1. Real HTTP Re-word Matrix (SQLite & TSV, Fast & AI, Selectors, Scope, Reorder, Rollback)
# =============================================================================

@pytest.mark.parametrize("backend", ["sqlite", "tsv"])
@pytest.mark.parametrize("provider", ["google", "intellifiller"])
@pytest.mark.parametrize("shape", ["complete", "visual", "legacy"])
def test_http_reword_matrix_preserves_exact_occurrence_across_backends_and_shapes(
    tmp_path: Path, backend: str, provider: str, shape: str
):
    with _reword_world(tmp_path, backend=backend, provider=provider) as env:
        before = env.snapshot()
        st, payload = _post_json(env.port, "/session/reword", env.target_payload(shape, sentence_idx=1))
        assert st == 200, payload
        expected_haus = "google: Haus" if provider == "google" else "trans_Haus"
        assert env.values() == {(1, 0): expected_haus, (2, 0): "tree"}

        twin = env.trans_twin if provider == "google" else env.ai_twin
        assert len(twin.requests) == 1
        if backend == "sqlite":
            other_before = next(w for w in before[ZID]["words"] if w["sentence_index"] == 2)
            other_after = next(w for w in env.snapshot()[ZID]["words"] if w["sentence_index"] == 2)
            assert other_after == other_before


@pytest.mark.parametrize("backend", ["sqlite", "tsv"])
@pytest.mark.parametrize("scope", [None, 0, 2], ids=["omitted-master", "explicit-master", "child"])
def test_http_reword_master_vs_child_sibling_propagation_scope(
    tmp_path: Path, backend: str, scope: int | None
):
    with _reword_world(tmp_path, backend=backend, provider="intellifiller") as env:
        env.seed(
            SIBLING_ZID,
            [
                ["7", "Haus", "Haus", "", "1", "Haus.", "", "", "", "0"],
                ["8", "Fremd", "Fremd", "keep-unrelated", "1", "Fremd.", "", "", "", "0"],
            ],
            text="Haus.",
            text_mode="single",
        )
        populated_zid = "20261214140003"
        foreign_zid = "20261214140004"
        env.seed(
            populated_zid,
            [["9", "Haus", "Haus", "keep-existing", "1", "Haus.", "", "", "", "0"]],
            text="Haus.",
            text_mode="single",
        )
        env.seed(
            foreign_zid,
            [["9", "Haus", "Haus", "", "1", "Haus.", "", "", "", "0"]],
            text="Haus.",
            language="en",
            text_mode="single",
        )
        sib_ch = env.subscribe(SIBLING_ZID)
        body = env.target_payload("complete")
        if scope is not None:
            body["sentence_idx"] = scope
        st, payload = _post_json(env.port, "/session/reword", body)
        assert st == 200, payload
        assert env.values() == {(1, 0): "trans_Haus", (2, 0): "tree"}

        is_master = scope in (None, 0)
        assert env.values(SIBLING_ZID) == {(1, 7): ("trans_Haus" if is_master else ""), (1, 8): "keep-unrelated"}
        assert env.values(populated_zid) == {(1, 9): "keep-existing"}
        assert env.values(foreign_zid) == {(1, 9): ""}
        assert len(_drain(sib_ch)) == (1 if is_master else 0)


@pytest.mark.parametrize("backend", ["sqlite", "tsv"])
def test_http_reword_reordered_rows_and_reversed_ai_output_preserve_target(tmp_path: Path, backend: str):
    def _reversed_enrich(rows: list[dict[str, Any]], payload: dict[str, Any]) -> list[dict[str, Any]]:
        _ = payload
        enriched = [
            {
                "row_id": r.get("row_id", 0),
                "WordDestination": f"ai_{r.get('WordSource')}",
                "WordSourceIPA": f"/{r.get('WordSource')}/",
                "WordSourceMorphologyAI": "Noun",
            }
            for r in rows
        ]
        return list(reversed(enriched))

    with _reword_world(tmp_path, backend=backend, provider="intellifiller", ai_enrich_fn=_reversed_enrich) as env:
        env.arbiter.sessions[ZID]["data_rows"].reverse()
        st, payload = _post_json(
            env.port,
            "/session/reword",
            env.target_payload("complete", row_ids=[1], sentence_idx=1),
        )
        assert st == 200, payload
        assert env.values() == {(1, 0): "ai_Haus", (2, 0): "tree"}


@pytest.mark.parametrize("backend", ["sqlite", "tsv"])
@pytest.mark.parametrize("provider", ["google", "intellifiller"])
@pytest.mark.parametrize(
    "invalid_kind",
    ["false", "mapping", "visual-mismatch", "visual-absent", "partial", "later-unknown", "contradictory-row"],
)
def test_http_reword_invalid_targets_reject_before_provider_or_storage(
    tmp_path: Path, backend: str, provider: str, invalid_kind: str
):
    with _reword_world(tmp_path, backend=backend, provider=provider) as env:
        valid = {"sentence_idx": 1, "token_order": 0}
        targets = {
            "false": False,
            "mapping": {},
            "visual-mismatch": [{"visual_idx": env.visual_idx("Baum"), "sentence_idx": 1}],
            "visual-absent": [{"visual_idx": 99999}],
            "partial": [{"sentence_idx": 1}],
            "later-unknown": [valid, {"sentence_idx": 99, "token_order": 0}],
            "contradictory-row": [{"sentence_idx": 2, "token_order": 0}],
        }[invalid_kind]
        before = env.snapshot()
        st, payload = _post_json(
            env.port,
            "/session/reword",
            env.target_payload(target_coordinates=targets, sentence_idx=1),
        )
        assert st == 400, payload
        assert env.trans_twin.requests == []
        assert env.ai_twin.requests == []
        assert env.snapshot() == before


@pytest.mark.parametrize("backend", ["sqlite", "tsv"])
def test_http_reword_invalid_provider_batch_rolls_back_zero_effect(tmp_path: Path, backend: str):
    # 1. AI provider returns empty WordDestination for row 1 of a 2-row batch -> zero effect
    def _broken_ai(rows: list[dict[str, Any]], payload: dict[str, Any]) -> list[dict[str, Any]]:
        _ = payload
        return [
            {
                "row_id": r.get("row_id", 0),
                "WordDestination": "ai_Haus" if r.get("WordSource") == "Haus" else "",
            }
            for r in rows
        ]

    with _reword_world(tmp_path / "ai_bad", backend=backend, provider="intellifiller", ai_enrich_fn=_broken_ai) as env:
        ch = env.subscribe(ZID)
        before = env.snapshot()
        st, err_ai = _post_json(
            env.port,
            "/session/reword",
            env.target_payload(
                row_ids=[0, 1],
                sentence_idx=1,
                target_coordinates=[
                    {"sentence_idx": 1, "token_order": 0},
                    {"sentence_idx": 2, "token_order": 0},
                ],
            ),
        )
        assert st == 500 and err_ai["error_code"] == "DESK_FAILED", err_ai
        assert env.snapshot() == before
        assert _drain(ch) == []

    # 2. Fast provider returns 503 in strict mode -> zero effect
    with _reword_world(tmp_path / "fast_bad", backend=backend, provider="google", failover_strategy="strict") as env:
        env.trans_twin.set_provider_mode("google", "503")
        ch = env.subscribe(ZID)
        before = env.snapshot()
        st, err_fast = _post_json(
            env.port,
            "/session/reword",
            env.target_payload(row_ids=[0], sentence_idx=1),
        )
        assert st == 500 and err_fast["error_code"] == "DESK_FAILED", err_fast
        assert env.snapshot() == before
        assert _drain(ch) == []


# =============================================================================
# 2. Multi-Lemma TSV 3-Tuple Disambiguation
# =============================================================================

def test_multi_lemma_tsv_three_tuple_disambiguation_preserves_shared_coordinates(tmp_path: Path):
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict(
        {
            "settings": {
                "default_language": "de",
                "default_target_language": "ru",
                "results_dir": str(results_dir),
            },
            "storage": {"backend": "tsv"},
            "server": {"api_key": TOKEN},
        }
    )
    resolved_paths = {
        "base_dir": str(tmp_path),
        "results_dir": str(results_dir),
        "storage_backend": "tsv",
        "anki_mapping_file": str(ROOT_DIR / "anki-mapping.ini"),
        "kardenwort_workspace": str(tmp_path),
    }
    arbiter = SessionArbiter(cfg, resolved_paths)
    try:
        tsv_path = results_dir / f"{ZID}.de.tsv"
        headers = [
            "TokenOrder", "Quotation", "WordSource", "SentenceSourceIndex",
            "SentenceSource", "WordDestination", "Goethe",
        ]
        rows = [
            ["2", "Haustuer", "Haus", "1", "Die Haustuer klemmt.", "house", ""],
            ["2", "Haustuer", "Tuer", "1", "Die Haustuer klemmt.", "door", ""],
            ["3", "klemmt", "klemmen", "1", "Die Haustuer klemmt.", "jam", ""],
        ]
        desk.save_tsv_rows_safely(tsv_path, ["# kardenwort"], headers, rows)
        adapter = desk.get_storage_adapter(cfg, resolved_paths)
        roles = {"sentence_index": "SentenceSourceIndex", "lemma": "WordSource", "goethe": "Goethe"}

        updates = [
            {"sentence_index": 1, "token_order": 2, "target_lemma": "Haus", "field": "Goethe", "value": "A1"},
            {"sentence_index": 1, "token_order": 2, "target_lemma": "Tuer", "field": "Goethe", "value": "A2"},
            # Ambiguous 2-tuple update on shared coordinate (1, 2) must be ignored
            {"sentence_index": 1, "token_order": 2, "field": "Goethe", "value": "COLLIDED"},
            # Unique coordinate (1, 3) updates via 2-tuple fallback
            {"sentence_index": 1, "token_order": 3, "field": "Goethe", "value": "B1"},
        ]
        _, out_headers, out_rows = arbiter._merge_reword_classification_tsv_locked(
            adapter, ZID, tsv_path, updates, roles
        )
        _, disk_headers, disk_rows = desk.load_tsv_rows(tsv_path)
        assert out_headers == disk_headers and out_rows == disk_rows
        by_lemma = {r[disk_headers.index("WordSource")]: r[disk_headers.index("Goethe")] for r in disk_rows}
        assert by_lemma == {"Haus": "A1", "Tuer": "A2", "klemmen": "B1"}
    finally:
        arbiter.enrichment_queue.shutdown()


# =============================================================================
# 3. Real HTTP Re-text & Failover (SQLite & TSV)
# =============================================================================

@pytest.mark.parametrize("backend", ["sqlite", "tsv"])
def test_http_retext_auth_failover_persistence_and_cold_recovery(tmp_path: Path, backend: str, monkeypatch):
    monkeypatch.setattr(desk, "is_network_online_multi", lambda *a, **kw: True)
    with _reword_world(
        tmp_path,
        backend=backend,
        provider="google",
        failover_strategy="chain",
        text_chain="google, deepl",
    ) as env:
        env.seed(SIBLING_ZID, BASE_ROWS)
        before_main = env.snapshot()
        ch = env.subscribe(ZID)

        # Wrong token rejected with 403 and zero provider/storage effects
        st_bad, _ = _post_json(
            env.port,
            "/session/retext",
            {"session_zid": ZID, "language": "de", "text_mode": "multi"},
            token="wrong-token",
        )
        assert st_bad == 403
        assert env.trans_twin.provider_calls == []
        assert env.snapshot() == before_main
        assert _drain(ch) == []

        # Google 429 fails over cleanly to DeepL
        env.trans_twin.set_provider_mode("google", "429")
        st_ok, body_ok = _post_json(
            env.port,
            "/session/retext",
            {"session_zid": ZID, "language": "de", "text_mode": "multi"},
        )
        assert st_ok == 200, body_ok
        data = body_ok["data"]
        assert data["sentences"] == {"1": "deepl: Haus.", "2": "deepl: Baum."}
        assert data["text_provenance"] == "live:deepl"
        assert data["active_text_provider"] == "deepl"

        # SSE broadcast delivered with stage == translated_text
        ev = ch.get(timeout=2.0)
        assert ev["stage"] == "translated_text"
        assert ev["sentences"] == {1: "deepl: Haus.", 2: "deepl: Baum."}

        # Words and sibling session untouched
        assert env.values(ZID) == {(1, 0): "house", (2, 0): "tree"}
        assert env.values(SIBLING_ZID) == {(1, 0): "house", (2, 0): "tree"}

        # Cold recovery on SQLite reads live:deepl from DB after clearing in-memory cache
        if backend == "sqlite":
            env.arbiter.sessions.clear()
            st_cold, cold = _get_json(env.port, f"/session/status?zid={ZID}")
            assert st_cold == 200
            assert cold["data"]["text_provenance"] == "live:deepl"
            assert "deepl: Haus." in cold["data"]["translatedText"]
            assert "deepl: Baum." in cold["data"]["translatedText"]


def _build_real_92col_rows(
    headers: list[str],
    specs: list[tuple[str, str, str, str, str, str]],
) -> list[list[str]]:
    """Build 92-column rows for the tracked anki-mapping.ini layout."""
    col = {name: idx for idx, name in enumerate(headers)}
    rows: list[list[str]] = []
    for sent_idx, lemma, word_dest, sent_src, sent_dst, sent_dst2 in specs:
        row = [""] * len(headers)
        row[col["Quotation"]] = lemma
        row[col["WordSource"]] = lemma
        row[col["WordDestination"]] = word_dest
        row[col["SentenceSourceIndex"]] = sent_idx
        row[col["SentenceSource"]] = sent_src
        row[col["SentenceDestination"]] = sent_dst
        row[col["SentenceDestination2"]] = sent_dst2
        row[col["DeskSelected"]] = "0"
        rows.append(row)
    return rows


def _seed_real_92col_session(
    env: _RewordEnv,
    zid: str,
    headers: list[str],
    specs: list[tuple[str, str, str, str, str, str]],
    *,
    text: str = "Haus.\nBaum.",
) -> dict[str, str]:
    rows = _build_real_92col_rows(headers, specs)
    sentences = [
        {
            "session_zid": zid,
            "sentence_index": int(sent_idx),
            "sentence_source": sent_src,
            "sentence_destination": sent_dst,
            "sentence_destination2": sent_dst2,
        }
        for sent_idx, _lemma, _wdest, sent_src, sent_dst, sent_dst2 in specs
    ]
    working = env.tsv_path(zid)
    env.adapter.save_session(
        session_zid=zid,
        slug=f"sess-{zid}",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text=text,
        headers=list(headers),
        data_rows=rows,
        comments=[],
        working_tsv_path=working,
        row_provenances={idx: "fixture:initial" for idx in range(len(rows))},
        sentences=sentences,
    )
    load_target = zid if env.backend == "sqlite" else working
    comments, cached_headers, cached_rows = env.adapter.load_tsv_rows(load_target)
    mapping = desk.load_anki_mapping(env.paths["anki_mapping_file"])
    roles = desk.get_role_fields(mapping, cached_headers)
    with env.arbiter._lock:
        env.arbiter.sessions[zid] = {
            "session_zid": zid,
            "language": "de",
            "target_lang": "ru",
            "text": text,
            "text_mode": "multi",
            "headers": cached_headers,
            "data_rows": cached_rows,
            "comments": comments,
            "tsv_path": str(working),
            "role_fields": roles,
            "row_provenances": {idx: "fixture:initial" for idx in range(len(rows))},
            "lock": threading.RLock(),
        }
        env.arbiter._bump_session_revision_locked(zid)
    env.zids.append(zid)
    return roles


def _sentence_cols_by_index(headers: list[str], rows: list[list[str]]) -> dict[int, tuple[str, str]]:
    idx_col = headers.index("SentenceSourceIndex")
    dst_col = headers.index("SentenceDestination")
    dst2_col = headers.index("SentenceDestination2")
    return {int(r[idx_col]): (r[dst_col], r[dst2_col]) for r in rows}


def _sentence_context_cols_by_index(
    headers: list[str],
    rows: list[list[str]],
) -> dict[int, tuple[str, str, str, str]]:
    idx_col = headers.index("SentenceSourceIndex")
    dst_l = headers.index("SentenceDestinationContextLeft")
    dst_r = headers.index("SentenceDestinationContextRight")
    dst2_l = headers.index("SentenceDestination2ContextLeft")
    dst2_r = headers.index("SentenceDestination2ContextRight")
    return {
        int(r[idx_col]): (r[dst_l], r[dst_r], r[dst2_l], r[dst2_r])
        for r in rows
    }


@pytest.mark.parametrize("backend", ["sqlite", "tsv"])
def test_persist_retext_rows_real_92col_mapping_preserves_dual_destination(tmp_path: Path, backend: str):
    """F7: _persist_retext_rows keeps SentenceDestination (main) and SentenceDestination2 (padded) distinct."""
    real_mapping_text = (ROOT_DIR / "anki-mapping.ini").read_text(encoding="utf-8")
    real_mapping = desk.load_anki_mapping(ROOT_DIR / "anki-mapping.ini")
    headers_92 = list(real_mapping["fields"].keys())
    assert len(headers_92) == 92

    zid = "20261220121101"
    specs = [
        ("1", "Haus", "house", "Haus.", "StaleMain1", "StalePad1"),
        ("2", "Baum", "tree", "Baum.", "StaleMain2", "StalePad2"),
    ]
    expected_cols = {1: ("Main1", "Pad1"), 2: ("Main2", "Pad2")}

    with _reword_world(tmp_path, backend=backend, mapping_text=real_mapping_text, seed_default=False) as env:
        roles = _seed_real_92col_session(env, zid, headers_92, specs)
        assert roles["sentence_destination"] == "SentenceDestination2"

        raw = desk.ProvenanceDict(
            {0: "Main1", 1: "Main2", "PADDED": {0: "Pad1", 1: "Pad2"}},
            provenance="live:google",
        )
        result = env.arbiter._persist_retext_updates(
            zid,
            raw,
            sentence_map={1: "Main1", 2: "Main2"},
            padded_map={1: "Pad1", 2: "Pad2"},
        )

        assert _sentence_cols_by_index(result["headers"], result["data_rows"]) == expected_cols
        warm = env.arbiter.sessions[zid]
        assert _sentence_cols_by_index(warm["headers"], warm["data_rows"]) == expected_cols
        assert result["fingerprint"] == warm["fingerprint"]

        if backend == "tsv":
            _, disk_headers, disk_rows = desk.load_tsv_rows(env.tsv_path(zid))
            assert _sentence_cols_by_index(disk_headers, disk_rows) == expected_cols
            assert result["fingerprint"] == desk.compute_content_fingerprint(disk_rows)
        else:
            expected_ctx = {1: ("", "Main2", "", "Pad2"), 2: ("Main1", "", "Pad1", "")}
            restored = env.adapter.restore_session(zid)
            assert _sentence_cols_by_index(restored["headers"], restored["data_rows"]) == expected_cols
            assert _sentence_context_cols_by_index(result["headers"], result["data_rows"]) == expected_ctx
            assert (
                _sentence_context_cols_by_index(warm["headers"], warm["data_rows"])
                == _sentence_context_cols_by_index(restored["headers"], restored["data_rows"])
                == expected_ctx
            )
            assert result["fingerprint"] == desk.canonical_sqlite_fingerprint(restored)
            db_sents = {
                s["sentence_index"]: (s["sentence_destination"], s["sentence_destination2"])
                for s in env.adapter.db.get_sentences_by_session(zid)
            }
            assert db_sents == expected_cols


def test_sqlite_retry_session_rows_real_92col_mapping_preserves_dual_destination(tmp_path: Path, monkeypatch):
    """F7: SQLite retry_session_rows keeps SentenceDestination (main) and SentenceDestination2 (padded) distinct."""
    real_mapping_text = (ROOT_DIR / "anki-mapping.ini").read_text(encoding="utf-8")
    real_mapping = desk.load_anki_mapping(ROOT_DIR / "anki-mapping.ini")
    headers_92 = list(real_mapping["fields"].keys())
    assert len(headers_92) == 92

    zid = "20261220121102"
    specs = [
        ("1", "Haus", "house", "Haus.", "", "StalePad1"),
        ("2", "Baum", "tree", "Baum.", "", "StalePad2"),
    ]
    expected_cols = {1: ("RetryMain1", "RetryPad1"), 2: ("RetryMain2", "RetryPad2")}
    expected_ctx = {1: ("", "RetryMain2", "", "RetryPad2"), 2: ("RetryMain1", "", "RetryPad1", "")}

    monkeypatch.setattr(
        "kardenwort_controller.translate_source_text",
        lambda *_a, **_kw: desk.ProvenanceDict(
            {0: "RetryMain1", 1: "RetryMain2", "PADDED": {0: "RetryPad1", 1: "RetryPad2"}},
            provenance="live:google",
        ),
    )

    with _reword_world(tmp_path, backend="sqlite", mapping_text=real_mapping_text, seed_default=False) as env:
        roles = _seed_real_92col_session(env, zid, headers_92, specs)
        assert roles["sentence_destination"] == "SentenceDestination2"

        result = env.arbiter.retry_session_rows(zid, language="de")
        warm = env.arbiter.sessions[zid]
        assert _sentence_cols_by_index(warm["headers"], warm["data_rows"]) == expected_cols

        restored = env.adapter.restore_session(zid)
        assert _sentence_cols_by_index(restored["headers"], restored["data_rows"]) == expected_cols
        assert (
            _sentence_context_cols_by_index(warm["headers"], warm["data_rows"])
            == _sentence_context_cols_by_index(restored["headers"], restored["data_rows"])
            == expected_ctx
        )
        db_sents = {
            s["sentence_index"]: (s["sentence_destination"], s["sentence_destination2"])
            for s in env.adapter.db.get_sentences_by_session(zid)
        }
        assert db_sents == expected_cols
        assert result["fingerprint"] == warm["fingerprint"] == desk.canonical_sqlite_fingerprint(restored)


def test_tsv_retry_session_rows_real_92col_mapping_preserves_dual_destination(tmp_path: Path, monkeypatch):
    """F7: Legacy TSV retry_session_rows keeps SentenceDestination (main) and SentenceDestination2 (padded)."""
    real_mapping_text = (ROOT_DIR / "anki-mapping.ini").read_text(encoding="utf-8")
    real_mapping = desk.load_anki_mapping(ROOT_DIR / "anki-mapping.ini")
    headers_92 = list(real_mapping["fields"].keys())
    assert len(headers_92) == 92

    zid = "20261220121103"
    specs = [
        ("1", "Haus", "house", "Haus.", "", "StalePad1"),
        ("2", "Baum", "tree", "Baum.", "", "StalePad2"),
    ]
    expected_cols = {1: ("RetryMain1", "RetryPad1"), 2: ("RetryMain2", "RetryPad2")}

    monkeypatch.setattr(
        "kardenwort_controller.translate_source_text",
        lambda *_a, **_kw: desk.ProvenanceDict(
            {0: "RetryMain1", 1: "RetryMain2", "PADDED": {0: "RetryPad1", 1: "RetryPad2"}},
            provenance="live:google",
        ),
    )

    with _reword_world(tmp_path, backend="tsv", mapping_text=real_mapping_text, seed_default=False) as env:
        roles = _seed_real_92col_session(env, zid, headers_92, specs)
        assert roles["sentence_destination"] == "SentenceDestination2"
        env.tsv_path(zid).with_suffix(".txt").write_text("Haus.\nBaum.", encoding="utf-8")

        result = env.arbiter.retry_session_rows(zid, language="de")
        warm = env.arbiter.sessions[zid]
        assert _sentence_cols_by_index(warm["headers"], warm["data_rows"]) == expected_cols

        _, disk_headers, disk_rows = desk.load_tsv_rows(env.tsv_path(zid))
        assert _sentence_cols_by_index(disk_headers, disk_rows) == expected_cols
        assert result["fingerprint"] == warm["fingerprint"] == desk.compute_content_fingerprint(disk_rows)


# =============================================================================
# 4. SessionArbiter Concurrent Save / Delete / Sibling Eviction Reconciliation
# =============================================================================

def test_session_arbiter_concurrent_edit_delete_and_soft_deleted_sibling_eviction(tmp_path: Path):
    # Case A & B: Gated IntelliFillerTwin interleaves real reword_session with concurrent save_session
    with _reword_world(tmp_path, backend="sqlite", provider="intellifiller", ai_gated=True) as env:
        errors: list[BaseException] = []

        def _run_reword_row0():
            try:
                env.arbiter.reword_session(
                    ZID,
                    selected_rows=[0],
                    language="de",
                    sentence_idx=1,
                    target_coordinates=[{"sentence_idx": 1, "token_order": 0}],
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        # Case A: concurrent edit on row 1 during gated reword of row 0
        t1 = threading.Thread(target=_run_reword_row0)
        t1.start()
        assert env.ai_twin.on_request_event.wait(timeout=5.0)
        env.arbiter.save_session(
            session_zid=ZID,
            deltas=[
                {
                    "row_id": 1,
                    "sentence_idx": 2,
                    "token_order": 0,
                    "column": "WordDestination",
                    "value": "concurrent-edit",
                },
                {"row_id": 1, "sentence_idx": 2, "token_order": 0, "column": "DeskSelected", "value": "1"},
            ],
            language="de",
        )
        env.ai_twin.gate_event.set()
        t1.join(timeout=5.0)
        assert not errors, errors

        assert env.values(ZID) == {(1, 0): "trans_Haus", (2, 0): "concurrent-edit"}
        cached_rows = env.arbiter.sessions[ZID]["data_rows"]
        cached_headers = env.arbiter.sessions[ZID]["headers"]
        by_s = {int(r[cached_headers.index("SentenceSourceIndex")]): r for r in cached_rows}
        assert by_s[1][cached_headers.index("WordDestination")] == "trans_Haus"
        assert by_s[2][cached_headers.index("WordDestination")] == "concurrent-edit"
        assert by_s[2][cached_headers.index("DeskSelected")] == "1"

        # Case B: concurrent _delete on row 1 (with SaveReceipt) during gated reword of row 0 -> zero resurrection
        env.ai_twin.gate_event.clear()
        env.ai_twin.on_request_event.clear()
        t2 = threading.Thread(target=_run_reword_row0)
        t2.start()
        assert env.ai_twin.on_request_event.wait(timeout=5.0)
        del_delta = {"row_id": 1, "sentence_idx": 2, "token_order": 0, "column": "_delete", "value": True}
        req_id = f"{int(time.time()):010d}-{'a' * 32}"
        receipt = SaveReceipt.from_snapshot(req_id, ZID, [del_delta], None, "de")
        env.arbiter.save_session(session_zid=ZID, deltas=[del_delta], language="de", receipt=receipt)
        env.ai_twin.gate_event.set()
        t2.join(timeout=5.0)
        assert not errors, errors

        assert env.values(ZID) == {(1, 0): "trans_Haus"}
        db_coords = {(w["sentence_index"], w["token_order"]) for w in env.adapter.db.get_words_by_session(ZID)}
        assert db_coords == {(1, 0)}

        # Case C: soft-deleted SQLite sibling is evicted during propagate_enrichment_to_siblings with 0 SSE events
        live_sib = "20261214140010"
        dead_sib = "20261214140011"
        empty_row = [["0", "Haus", "Haus", "", "1", "Haus.", "", "", "", "0"]]
        env.seed(live_sib, empty_row, text="Haus.", text_mode="single")
        env.seed(dead_sib, empty_row, text="Haus.", text_mode="single")
        env.adapter.db.soft_delete_session(dead_sib)
        dead_ch = env.subscribe(dead_sib)

        env.arbiter.propagate_enrichment_to_siblings(
            {"Haus": {"WordDestination": "dom-ai", "word_provenance": "live:intellifiller"}},
            exclude_session_zid=ZID,
            language="de",
        )
        assert env.values(live_sib) == {(1, 0): "dom-ai"}
        assert dead_sib not in env.arbiter.sessions
        assert _drain(dead_ch) == []


# =============================================================================
# 5. Real AF_INET6 IPV6_V6ONLY=1 [::1] Stage Delivery
# =============================================================================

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
def test_normalize_loopback_connect_host_matrix(raw_host: str, expected: str):
    assert delivery.normalize_loopback_connect_host(raw_host) == expected


def test_deliver_stage_reaches_real_ipv6_wildcard_v6only_listener(tmp_path: Path):
    stage_token = "ipv6-stage-secret-token"
    cfg, paths, gd, _ = desk.load_config(ROOT_DIR / "config.ini")
    db_file = tmp_path / "ipv6_stage.db"
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    cfg.set("storage", "backend", "sqlite")
    cfg.set("storage", "sqlite_db_path", str(db_file))
    cfg.set("server", "host", "::")
    cfg.set("server", "api_key", stage_token)
    paths = dict(paths)
    paths.update(storage_backend="sqlite", sqlite_db_path=db_file, results_dir=results_dir)

    server = ControllerHTTPServer(("::", 0), _Http10Handler)
    assert server.address_family == socket.AF_INET6
    if os.name == "nt":
        assert server.socket.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 1

    cfg.set("server", "controller_port", str(server.server_port))
    cfg.set("server", "port", str(server.server_port))

    dispatcher = events.EventDispatcher.get_instance()
    stream_q = dispatcher.register_stream("ipv6-canonical-stream", [ZID])
    with _controller_runtime(server):
        server.disable_nagle_algorithm = True
        server.config = cfg
        server.resolved_paths = paths
        server.goldendict = dict(gd, server_host="::", server_port=server.server_port)
        server.api_key = stage_token
        server.seq_counter = 0
        server.seq_lock = threading.Lock()
        server.start_time = 0.0
        server.arbiter = SessionArbiter(cfg, paths)
        server.arbiter.goldendict = server.goldendict
        server.supervisor = ProcessSupervisor(cfg, paths, enabled=False)
        refresh_preferences(cfg, paths)
        server.ui_cfg = desk.resolve_ui_config(cfg)

        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            local_dispatcher = events.EventDispatcher()
            local_dispatcher.controller_owned = False
            with delivery.controller_producer():
                delivery.deliver_stage(
                    cfg,
                    ZID,
                    {"type": "update", "stage": "source", "status": "success"},
                    local_dispatcher,
                )
            ev = stream_q.get(timeout=3.0)
            assert ev["stage"] == "source" and ev["status"] == "success"

            with urllib.request.urlopen(f"http://[::1]:{server.server_port}/api/v1/health", timeout=3.0) as resp:
                assert resp.status == 200
            if os.name == "nt":
                with pytest.raises((urllib.error.URLError, ConnectionRefusedError, OSError)):
                    urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/api/v1/health", timeout=1.5)
        finally:
            dispatcher.unregister_stream("ipv6-canonical-stream", stream_q)
            server.shutdown()
            thread.join(timeout=5.0)


# =============================================================================
# 6. Seeded Property Test #3: SessionArbiter Race & Save-Receipt Invariant
# =============================================================================

def _next_req_id(rng: random.Random, epoch_now: int) -> str:
    return f"{epoch_now:010d}-{rng.getrandbits(128):032x}"


def _assert_arbiter_matches_model(
    env: _RewordEnv,
    zid: str,
    model: dict[tuple[int, int], dict[str, Any]],
) -> None:
    db_words = {(w["sentence_index"], w["token_order"]): w for w in env.adapter.db.get_words_by_session(zid)}
    expected_alive = {c for c, st in model.items() if st["alive"]}
    assert set(db_words.keys()) == expected_alive

    for coord in expected_alive:
        row = db_words[coord]
        assert row["word_destination"] == model[coord]["word_destination"]
        assert "," not in (row["word_destination"] or "")
        assert bool(row["selected"]) is model[coord]["selected"]

    if zid in env.arbiter.sessions:
        sess = env.arbiter.sessions[zid]
        hdrs = sess["headers"]
        s_col = hdrs.index("SentenceSourceIndex")
        t_col = hdrs.index("TokenOrder")
        d_col = hdrs.index("WordDestination")
        sel_col = hdrs.index("DeskSelected")
        cached = {
            (int(r[s_col]), int(r[t_col])): (r[d_col], r[sel_col] == "1")
            for r in sess["data_rows"]
        }
        assert set(cached.keys()) == expected_alive
        for coord in expected_alive:
            assert cached[coord] == (model[coord]["word_destination"], model[coord]["selected"])


def test_property_session_arbiter_races_and_save_receipts_seeded(tmp_path: Path):
    """Seeded Property Test #3: 130 deterministic ops including gated concurrent races & SaveReceipts."""
    prop_zid = "20261214149999"
    shared_lemmas = ["Haus", "Weg", "Zeit"]
    init_rows: list[list[str]] = []
    model: dict[tuple[int, int], dict[str, Any]] = {}
    for s_idx in range(1, 4):
        sent_text = f"Satz {s_idx} Haus Weg Zeit."
        for t_idx in range(3):
            lemma = shared_lemmas[(s_idx + t_idx) % len(shared_lemmas)]
            dest = f"init_s{s_idx}_t{t_idx}"
            init_rows.append([str(t_idx), lemma, lemma, dest, str(s_idx), sent_text, f"T{s_idx}", "", "", "0"])
            model[(s_idx, t_idx)] = {"alive": True, "lemma": lemma, "word_destination": dest, "selected": False}

    rng = random.Random(202612143)
    epoch_now = int(time.time())
    deleted_receipts: dict[tuple[int, int], str] = {}

    with _reword_world(tmp_path, backend="sqlite", provider="google", ai_gated=False) as env:
        env.seed(
            prop_zid,
            init_rows,
            text="\n".join(f"Satz {i} Haus Weg Zeit." for i in range(1, 4)),
            text_mode="multi",
        )

        for step in range(130):
            alive = sorted(c for c, st in model.items() if st["alive"])
            deleted = sorted(deleted_receipts.keys())
            op = rng.choices(
                [
                    "save_edit",
                    "save_toggle_select",
                    "save_stale",
                    "delete_receipt",
                    "undo_receipt",
                    "reword_fast",
                    "race_reword_vs_edit",
                    "race_reword_vs_delete",
                    "cold_reload",
                ],
                weights=[24, 14, 8, 10, 10, 14, 8, 6, 6],
                k=1,
            )[0]

            if op == "save_edit" and alive:
                s_idx, t_idx = rng.choice(alive)
                new_val = f"ed{step}_s{s_idx}_t{t_idx}"
                env.arbiter.save_session(
                    prop_zid,
                    [
                        {
                            "row_id": t_idx,
                            "sentence_idx": s_idx,
                            "token_order": t_idx,
                            "column": "WordDestination",
                            "value": new_val,
                        }
                    ],
                    language="de",
                )
                model[(s_idx, t_idx)]["word_destination"] = new_val

            elif op == "save_toggle_select" and alive:
                s_idx, t_idx = rng.choice(alive)
                new_sel = not model[(s_idx, t_idx)]["selected"]
                env.arbiter.save_session(
                    prop_zid,
                    [
                        {
                            "row_id": t_idx,
                            "sentence_idx": s_idx,
                            "token_order": t_idx,
                            "column": "DeskSelected",
                            "value": "1" if new_sel else "0",
                        }
                    ],
                    language="de",
                )
                model[(s_idx, t_idx)]["selected"] = new_sel

            elif op == "save_stale" and alive:
                s_idx, t_idx = rng.choice(alive)
                with pytest.raises(StructuredError) as stale_exc:
                    env.arbiter.save_session(
                        prop_zid,
                        [
                            {
                                "row_id": t_idx,
                                "sentence_idx": s_idx,
                                "token_order": t_idx,
                                "column": "WordDestination",
                                "value": "bad",
                            }
                        ],
                        fingerprint="stale-fingerprint-xyz",
                        language="de",
                    )
                assert stale_exc.value.error_code == ErrorCode.ROW_STALE

            elif op == "delete_receipt" and len(alive) > 3:
                s_idx, t_idx = rng.choice(alive)
                delta = {
                    "row_id": t_idx,
                    "sentence_idx": s_idx,
                    "token_order": t_idx,
                    "column": "_delete",
                    "value": True,
                }
                req_id = _next_req_id(rng, epoch_now)
                receipt = SaveReceipt.from_snapshot(req_id, prop_zid, [delta], None, "de")
                env.arbiter.save_session(prop_zid, [delta], language="de", receipt=receipt)
                model[(s_idx, t_idx)]["alive"] = False
                deleted_receipts[(s_idx, t_idx)] = req_id

            elif op == "undo_receipt" and deleted:
                s_idx, t_idx = rng.choice(deleted)
                orig_req_id = deleted_receipts.pop((s_idx, t_idx))
                delta = {
                    "row_id": t_idx,
                    "sentence_idx": s_idx,
                    "token_order": t_idx,
                    "column": "_delete",
                    "value": False,
                    "restore_receipt": orig_req_id,
                }
                undo_receipt = SaveReceipt.from_snapshot(_next_req_id(rng, epoch_now), prop_zid, [delta], None, "de")
                env.arbiter.save_session(prop_zid, [delta], language="de", receipt=undo_receipt)
                model[(s_idx, t_idx)]["alive"] = True

            elif op == "reword_fast" and alive:
                s_idx, t_idx = rng.choice(alive)
                env.config.set("pipeline", "lemma_reprocess_provider", "google")
                env.arbiter.reword_session(
                    prop_zid,
                    language="de",
                    sentence_idx=s_idx,
                    target_coordinates=[{"sentence_idx": s_idx, "token_order": t_idx}],
                )
                model[(s_idx, t_idx)]["word_destination"] = f"google: {model[(s_idx, t_idx)]['lemma']}"

            elif op in ("race_reword_vs_edit", "race_reword_vs_delete") and len(alive) > 3:
                coord_a, coord_b = rng.sample(alive, 2)
                s_a, t_a = coord_a
                s_b, t_b = coord_b
                env.config.set("pipeline", "lemma_reprocess_provider", "intellifiller")
                env.ai_twin.gate_event.clear()
                env.ai_twin.on_request_event.clear()
                race_errors: list[BaseException] = []

                def _worker_ai(sa: int = s_a, ta: int = t_a) -> None:
                    try:
                        env.arbiter.reword_session(
                            prop_zid,
                            language="de",
                            sentence_idx=sa,
                            target_coordinates=[{"sentence_idx": sa, "token_order": ta}],
                        )
                    except BaseException as exc:  # noqa: BLE001
                        race_errors.append(exc)

                worker = threading.Thread(target=_worker_ai)
                worker.start()
                try:
                    assert env.ai_twin.on_request_event.wait(timeout=5.0)
                    if op == "race_reword_vs_edit":
                        race_val = f"race{step}_s{s_b}_t{t_b}"
                        env.arbiter.save_session(
                            prop_zid,
                            [
                                {
                                    "row_id": t_b,
                                    "sentence_idx": s_b,
                                    "token_order": t_b,
                                    "column": "WordDestination",
                                    "value": race_val,
                                }
                            ],
                            language="de",
                        )
                        model[coord_b]["word_destination"] = race_val
                    else:
                        del_delta = {
                            "row_id": t_b,
                            "sentence_idx": s_b,
                            "token_order": t_b,
                            "column": "_delete",
                            "value": True,
                        }
                        req_id = _next_req_id(rng, epoch_now)
                        rcpt = SaveReceipt.from_snapshot(req_id, prop_zid, [del_delta], None, "de")
                        env.arbiter.save_session(prop_zid, [del_delta], language="de", receipt=rcpt)
                        model[coord_b]["alive"] = False
                        deleted_receipts[coord_b] = req_id
                finally:
                    env.ai_twin.gate_event.set()
                    worker.join(timeout=5.0)

                assert not race_errors, race_errors
                model[coord_a]["word_destination"] = f"trans_{model[coord_a]['lemma']}"

            elif op == "cold_reload":
                env.arbiter.sessions.clear()
                restored = env.adapter.restore_session(prop_zid)
                r_hdrs = restored["headers"]
                r_s = r_hdrs.index("SentenceSourceIndex")
                r_t = r_hdrs.index("TokenOrder")
                r_d = r_hdrs.index("WordDestination")
                r_sel = r_hdrs.index("DeskSelected")
                restored_map = {
                    (int(r[r_s]), int(r[r_t])): (r[r_d], r[r_sel] == "1")
                    for r in restored["data_rows"]
                }
                expected_alive = {c for c, st in model.items() if st["alive"]}
                assert set(restored_map.keys()) == expected_alive
                for coord in expected_alive:
                    assert restored_map[coord] == (model[coord]["word_destination"], model[coord]["selected"])

            _assert_arbiter_matches_model(env, prop_zid, model)


def test_property_same_cell_conflict_races_edit_and_delete_coord_a_equals_coord_b(tmp_path: Path):
    """Step 7.5 Task 5.3: Property #3 same-cell races (coord_a == coord_b) keep DB/cache parity and never resurrect."""
    zid = "20261216149988"
    init_rows = [
        ["0", "Haus", "Haus", "init_haus", "1", "Das Haus.", "Дом.", "", "", "0"],
        ["1", "Baum", "Baum", "init_baum", "1", "Das Haus.", "Дом.", "", "", "0"],
    ]

    # Case 1: Gated AI reword on (1, 0) racing against user save_session edit on the SAME (1, 0)
    with _reword_world(tmp_path / "same_edit", backend="sqlite", provider="intellifiller", ai_gated=True) as env:
        env.seed(zid, init_rows, text="Das Haus.", text_mode="single")
        env.ai_twin.gate_event.clear()
        env.ai_twin.on_request_event.clear()
        race_errors: list[BaseException] = []

        def _reword_same_cell() -> None:
            try:
                env.arbiter.reword_session(
                    zid,
                    language="de",
                    sentence_idx=1,
                    target_coordinates=[{"sentence_idx": 1, "token_order": 0}],
                )
            except BaseException as exc:  # noqa: BLE001
                race_errors.append(exc)

        worker = threading.Thread(target=_reword_same_cell)
        worker.start()
        try:
            assert env.ai_twin.on_request_event.wait(timeout=5.0)
            env.arbiter.save_session(
                zid,
                [
                    {
                        "row_id": 0,
                        "sentence_idx": 1,
                        "token_order": 0,
                        "column": "WordDestination",
                        "value": "user_same_cell_edit",
                    }
                ],
                language="de",
            )
        finally:
            env.ai_twin.gate_event.set()
            worker.join(timeout=5.0)

        assert not race_errors, race_errors
        db_words = {(w["sentence_index"], w["token_order"]): w for w in env.adapter.db.get_words_by_session(zid)}
        assert set(db_words.keys()) == {(1, 0), (1, 1)}
        assert db_words[(1, 0)]["word_destination"] in {"user_same_cell_edit", "trans_Haus"}
        assert db_words[(1, 1)]["word_destination"] == "init_baum"
        # Arbiter memory cache and SQLite DB MUST match identically after the same-cell race
        sess = env.arbiter.sessions[zid]
        hdrs = sess["headers"]
        d_col = hdrs.index("WordDestination")
        t_col = hdrs.index("TokenOrder")
        cached = {int(r[t_col]): r[d_col] for r in sess["data_rows"]}
        assert cached[0] == db_words[(1, 0)]["word_destination"]
        assert cached[1] == "init_baum"

    # Case 2: Gated AI reword on (1, 0) racing against user _delete on the SAME (1, 0) -> never resurrected
    with _reword_world(tmp_path / "same_del", backend="sqlite", provider="intellifiller", ai_gated=True) as env:
        env.seed(zid, init_rows, text="Das Haus.", text_mode="single")
        env.ai_twin.gate_event.clear()
        env.ai_twin.on_request_event.clear()
        del_errors: list[BaseException] = []

        def _reword_deleted_cell() -> None:
            try:
                env.arbiter.reword_session(
                    zid,
                    language="de",
                    sentence_idx=1,
                    target_coordinates=[{"sentence_idx": 1, "token_order": 0}],
                )
            except BaseException as exc:  # noqa: BLE001
                del_errors.append(exc)

        worker = threading.Thread(target=_reword_deleted_cell)
        worker.start()
        try:
            assert env.ai_twin.on_request_event.wait(timeout=5.0)
            del_delta = {
                "row_id": 0,
                "sentence_idx": 1,
                "token_order": 0,
                "column": "_delete",
                "value": True,
            }
            req_id = f"{int(time.time()):010d}-{'b' * 32}"
            rcpt = SaveReceipt.from_snapshot(req_id, zid, [del_delta], None, "de")
            env.arbiter.save_session(zid, [del_delta], language="de", receipt=rcpt)
        finally:
            env.ai_twin.gate_event.set()
            worker.join(timeout=5.0)

        db_words = {(w["sentence_index"], w["token_order"]): w for w in env.adapter.db.get_words_by_session(zid)}
        assert (1, 0) not in db_words, "In-flight reword must NEVER resurrect a deleted occurrence"
        assert set(db_words.keys()) == {(1, 1)}
        restored = env.adapter.restore_session(zid)
        assert len(restored["data_rows"]) == 1


# =============================================================================
# 7. Phase 5 (F6): Affirmative work_coverage on /session/status & Vanished Target
# =============================================================================

def test_session_status_reports_affirmative_work_coverage_and_detects_vanished_target(tmp_path: Path):
    """Task 5.1/5.2: /session/status (warm, cold, committed=1) returns bounded affirmative work_coverage."""
    zid = "20261220190101"
    contraction_rows = [
        ["0", "Im", "in", "[FAILED]", "1", "Im Haus.", "A pause... then more.", "", "", "0"],
        ["0", "Im", "der", "art", "1", "Im Haus.", "A pause... then more.", "", "", "0"],
    ]
    with _reword_world(tmp_path, backend="sqlite", provider="google", seed_default=False) as env:
        env.seed(zid, contraction_rows, text="Im Haus.", text_mode="single")
        with env.adapter.db.get_connection() as conn:
            conn.execute(
                "UPDATE sentences SET text_provenance = 'live:google' WHERE session_zid = ? AND sentence_index = 1;",
                (zid,),
            )
            conn.execute(
                "UPDATE words SET word_destination = '[FAILED]', word_provenance = NULL "
                "WHERE session_zid = ? AND lemma = 'in';",
                (zid,),
            )
            conn.execute(
                "UPDATE words SET word_provenance = 'live:google' WHERE session_zid = ? AND lemma = 'der';",
                (zid,),
            )

        # Warm, cold, and committed=1 agree on unresolved_work and affirmative work_coverage.
        for mode in ("warm", "cold", "committed"):
            if mode == "cold":
                env.arbiter.sessions.clear()
            suffix = "&committed=1" if mode == "committed" else ""
            st, body = _get_json(env.port, f"/session/status?zid={zid}{suffix}")
            assert st == 200, (mode, body)
            data = body["data"]
            assert data["unresolved_work"] == {
                "text": {"state": "complete", "sentence_indices": []},
                "lemmas": [{"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "in"}],
            }
            cov = data["work_coverage"]
            assert cov["version"] == 1
            assert cov["available"] is True
            assert cov["session_zid"] == zid
            assert type(cov["revision"]) is int and cov["revision"] >= 0
            assert cov["truncated"] is False
            assert cov["sentences"] == [{"sentence_index": 1, "state": "complete"}]
            assert cov["lemmas"] == [
                {"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "in"},
                {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "der"},
            ]

        # Vanished target: concurrent delete removes failed 'in' while 'der' remains.
        with env.adapter.db.get_connection() as conn:
            conn.execute("DELETE FROM words WHERE session_zid = ? AND lemma = 'in';", (zid,))
        st_del, body_del = _get_json(env.port, f"/session/status?zid={zid}&committed=1")
        assert st_del == 200, body_del
        del_data = body_del["data"]
        assert del_data["unresolved_work"]["lemmas"] == []
        # Coverage omits 'in' while retaining 'der', allowing affirmative check to catch the vanished row.
        assert del_data["work_coverage"]["lemmas"] == [
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "der"}
        ]

        # Running worker projects pending across both unresolved_work and work_coverage.
        with env.adapter.db.get_connection() as conn:
            conn.execute("UPDATE sessions SET worker_status = 'running' WHERE zid = ?;", (zid,))
        st_pend, body_pend = _get_json(env.port, f"/session/status?zid={zid}&committed=1")
        assert st_pend == 200, body_pend
        assert body_pend["data"]["unresolved_work"]["text"]["state"] == "pending"
        assert body_pend["data"]["work_coverage"]["sentences"] == [{"sentence_index": 1, "state": "pending"}]
        assert body_pend["data"]["work_coverage"]["lemmas"] == [
            {"sentence_idx": 1, "token_order": 0, "state": "pending", "target_lemma": "der"}
        ]

        # Legacy zero-based sentence_index reports unavailable coverage.
        legacy_zid = "20261220190102"
        env.adapter.save_session(
            session_zid=legacy_zid,
            slug="legacy-zero",
            source_language="de",
            target_language="ru",
            text_mode="single",
            source_raw_text="Der Hund.",
            headers=["WordSource", "WordDestination", "TokenOrder"],
            data_rows=[["Hund", "", "0"]],
            sentences=[{"sentence_index": 0, "sentence_source": "Der Hund.", "sentence_destination": "The dog."}],
        )
        st_leg, body_leg = _get_json(env.port, f"/session/status?zid={legacy_zid}")
        assert st_leg == 200, body_leg
        assert body_leg["data"]["work_coverage"]["available"] is False
        assert body_leg["data"]["work_coverage"]["version"] == 1
        assert body_leg["data"]["work_coverage"]["session_zid"] == legacy_zid


# =============================================================================
# 8. Phase 5 (Task 5.5): Independent Real-Mapping Re-text & Retry Verification
# =============================================================================

@pytest.mark.parametrize("backend", ["sqlite", "tsv"])
def test_task_5_5_http_retext_and_retry_real_92col_mapping_empty_unchanged_failed_late(
    tmp_path: Path, backend: str
):
    """Task 5.5: Independent HTTP Re-text/Retry check with real 92-col mapping and translated padding."""
    real_mapping_text = (ROOT_DIR / "anki-mapping.ini").read_text(encoding="utf-8")
    real_mapping = desk.load_anki_mapping(ROOT_DIR / "anki-mapping.ini")
    headers_92 = list(real_mapping["fields"].keys())
    assert len(headers_92) == 92

    gate = threading.Event()
    entered = threading.Event()
    state = {"mode": "normal", "prefix": "p1"}

    def _custom_translate(provider: str, text: str, _source: str, _target: str) -> str:
        if state["mode"] == "empty":
            return ""
        if state["mode"] == "gated":
            entered.set()
            assert gate.wait(timeout=5.0)
        lines = text.splitlines()
        return "\n".join(f"{state['prefix']} {provider}: {line}" for line in lines)

    def _expected_dual(prefix: str, provider: str) -> dict[int, tuple[str, str]]:
        m1 = f"{prefix} {provider}: Haus eins."
        m2 = f"{prefix} {provider}: Baum zwei."
        padded = desk.pad_translated_sentences([m1, m2], words_before=1, words_after=1, max_words=0)
        assert padded[0] != m1 and padded[1] != m2
        return {1: (m1, padded[0]), 2: (m2, padded[1])}

    zid = "20261220190501"
    specs = [
        ("1", "Haus", "house", "Haus eins.", "OldMain1", "OldPad1"),
        ("2", "Baum", "tree", "Baum zwei.", "OldMain2", "OldPad2"),
    ]

    with _reword_world(
        tmp_path,
        backend=backend,
        mapping_text=real_mapping_text,
        seed_default=False,
        failover_strategy="strict",
        text_chain="google",
    ) as env:
        env.trans_twin._translate_fn = _custom_translate
        env.config.set("settings", "anki_context_mode", "both")
        env.config.set("settings", "anki_translated_context_words_before", "1")
        env.config.set("settings", "anki_translated_context_words_after", "1")
        if not env.config.has_section("translation"):
            env.config.add_section("translation")
        env.config.set("translation", "translation_max_retries", "1")
        roles = _seed_real_92col_session(env, zid, headers_92, specs, text="Haus eins.\nBaum zwei.")
        assert roles["sentence_destination"] == "SentenceDestination2"
        if backend == "tsv":
            env.tsv_path(zid).with_suffix(".txt").write_text("Haus eins.\nBaum zwei.", encoding="utf-8")

        def _assert_all_layers(expected_cols: dict[int, tuple[str, str]], returned_data: dict[str, Any]) -> None:
            ret_rows = returned_data["data_rows"]
            assert _sentence_cols_by_index(headers_92, ret_rows) == expected_cols
            warm = env.arbiter.sessions[zid]
            assert _sentence_cols_by_index(warm["headers"], warm["data_rows"]) == expected_cols
            assert returned_data["fingerprint"] == warm["fingerprint"]
            if backend == "sqlite":
                reopened = desk.SqliteStorageAdapter(
                    config=env.config,
                    resolved_paths=env.paths,
                    db_path=env.paths["sqlite_db_path"],
                    read_only=True,
                )
                restored = reopened.restore_session(zid)
                assert _sentence_cols_by_index(restored["headers"], restored["data_rows"]) == expected_cols
                db_sents = {
                    s["sentence_index"]: (s["sentence_destination"], s["sentence_destination2"])
                    for s in reopened.db.get_sentences_by_session(zid)
                }
                assert db_sents == expected_cols
                assert returned_data["fingerprint"] == desk.canonical_sqlite_fingerprint(restored)
            else:
                _, disk_h, disk_r = desk.load_tsv_rows(env.tsv_path(zid))
                assert _sentence_cols_by_index(disk_h, disk_r) == expected_cols
                assert returned_data["fingerprint"] == desk.compute_content_fingerprint(disk_r)

        # 1. Normal Re-text through real HTTP + real TranslationTwin produces distinct main != padded.
        st_ok, body_ok = _post_json(
            env.port, "/session/retext", {"session_zid": zid, "language": "de", "text_mode": "multi"}
        )
        assert st_ok == 200, body_ok
        exp1 = _expected_dual("p1", "google")
        _assert_all_layers(exp1, body_ok["data"])

        # 2. Unchanged Re-text keeps exact main/padded and fingerprint inputs consistent.
        st_same, body_same = _post_json(
            env.port, "/session/retext", {"session_zid": zid, "language": "de", "text_mode": "multi"}
        )
        assert st_same == 200, body_same
        _assert_all_layers(exp1, body_same["data"])

        # 3. Empty provider output rejects with HTTP 500 DESK_FAILED and preserves all layers.
        before_empty = env.snapshot()
        before_fp = env.arbiter.sessions[zid]["fingerprint"]
        state["mode"] = "empty"
        st_empty, body_empty = _post_json(
            env.port, "/session/retext", {"session_zid": zid, "language": "de", "text_mode": "multi"}
        )
        assert st_empty == 500 and body_empty["error_code"] == "DESK_FAILED", body_empty
        assert env.snapshot() == before_empty
        assert env.arbiter.sessions[zid]["fingerprint"] == before_fp

        # 4. Late Re-text racing with concurrent WordDestination edit preserves BOTH edit and dual destinations.
        state["mode"] = "gated"
        state["prefix"] = "p2"
        holder: dict[str, Any] = {}

        def _run_late_retext() -> None:
            holder["result"] = _post_json(
                env.port, "/session/retext", {"session_zid": zid, "language": "de", "text_mode": "multi"}
            )

        t = threading.Thread(target=_run_late_retext)
        t.start()
        try:
            assert entered.wait(timeout=5.0)
            edit_item = {
                "row_id": 0,
                "sentence_idx": 1,
                "token_order": 0,
                "column": "WordDestination",
                "value": "concurrent-haus",
            }
            if backend == "sqlite":
                env.arbiter.save_session(zid, [edit_item], language="de")
            else:
                with pytest.raises(StructuredError) as man_err:
                    env.arbiter.save_session(zid, [edit_item], language="de")
                assert man_err.value.error_code == ErrorCode.INVALID_STATE
        finally:
            gate.set()
            t.join(timeout=5.0)
        st_late, body_late = holder["result"]
        assert st_late == 200, body_late
        exp2 = _expected_dual("p2", "google")
        _assert_all_layers(exp2, body_late["data"])

        def _word_dest_s1() -> str:
            if backend == "sqlite":
                return env.values(zid)[(1, 0)]
            _, h_cur, r_cur = desk.load_tsv_rows(env.tsv_path(zid))
            s_i = h_cur.index("SentenceSourceIndex")
            w_i = h_cur.index("WordDestination")
            return next(row[w_i] for row in r_cur if int(row[s_i]) == 1)

        expected_w0 = "concurrent-haus" if backend == "sqlite" else "house"
        assert _word_dest_s1() == expected_w0

        # 5. Retry recovers cleared sentences with distinct main != padded across all layers.
        state["mode"] = "normal"
        state["prefix"] = "p3"
        if backend == "sqlite":
            with env.adapter.db.get_connection() as conn:
                conn.execute("UPDATE sentences SET sentence_destination = '' WHERE session_zid = ?;", (zid,))
        else:
            comments, h_disk, r_disk = desk.load_tsv_rows(env.tsv_path(zid))
            sd_idx = h_disk.index("SentenceDestination")
            for row in r_disk:
                row[sd_idx] = ""
            desk.save_tsv_rows_safely(env.tsv_path(zid), comments, h_disk, r_disk)
            env.arbiter.sessions[zid]["data_rows"] = r_disk
        st_ret, body_ret = _post_json(env.port, "/session/retry", {"session_zid": zid, "language": "de"})
        assert st_ret == 200, body_ret
        exp3 = _expected_dual("p3", "google")
        _assert_all_layers(exp3, body_ret["data"])
        assert _word_dest_s1() == expected_w0

        # 6. Failed provider (503 strict) rejects Re-text with zero mutations (run last because cooldown triggers).
        before_fail = env.snapshot()
        env.trans_twin.set_provider_mode("google", "503")
        st_fail, body_fail = _post_json(
            env.port, "/session/retext", {"session_zid": zid, "language": "de", "text_mode": "multi"}
        )
        assert st_fail == 500 and body_fail["error_code"] == "DESK_FAILED", body_fail
        assert env.snapshot() == before_fail
        env.trans_twin.set_provider_mode("google", "ok")


def test_task_5_5_single_destination_mapping_never_clobbers_main_with_padded(tmp_path: Path):
    """Task 5.5: Single-destination layout stores main exactly once without padded overwrite."""
    mapping_text = REWORD_MAPPING
    zid = "20261220190502"
    with _reword_world(tmp_path, backend="sqlite", mapping_text=mapping_text, seed_default=False) as env:
        env.config.set("settings", "anki_context_mode", "both")
        env.config.set("settings", "anki_translated_context_words_before", "1")
        env.config.set("settings", "anki_translated_context_words_after", "1")
        env.seed(zid, [["0", "Haus", "Haus", "house", "1", "Haus eins.", "Old1.", "/h/", "n.", "0"],
                       ["0", "Baum", "Baum", "tree", "2", "Baum zwei.", "Old2.", "/b/", "n.", "0"]],
                 text="Haus eins.\nBaum zwei.", text_mode="multi")
        st, body = _post_json(env.port, "/session/retext", {"session_zid": zid, "language": "de", "text_mode": "multi"})
        assert st == 200, body
        h = env.arbiter.sessions[zid]["headers"]
        r = body["data"]["data_rows"]
        s_col = h.index("SentenceSourceIndex")
        d_col = h.index("SentenceDestination")
        got = {int(row[s_col]): row[d_col] for row in r}
        assert got == {1: "google: Haus eins.", 2: "google: Baum zwei."}


# =============================================================================
# 9. Phase 5 (Task 5.6): Failed Sentence Read Is Distinct From Empty Work
# =============================================================================

@pytest.mark.parametrize("cached_sent_dest", ["Cached house.", ""], ids=["cached-complete", "cached-empty"])
def test_task_5_6_failed_sqlite_sentence_read_emits_failure_without_provider_dispatch(
    tmp_path: Path, cached_sent_dest: str
):
    """Task 5.6: Failed authoritative SQLite sentence read never falls back to empty/cached work."""
    zid = "20261220190901"
    rows = [["0", "Haus", "Haus", "", "1", "Private source sentence.", cached_sent_dest, "", "", "0"]]
    with _reword_world(tmp_path, backend="sqlite", provider="google", seed_default=False) as env:
        env.config.set("triggers", "run_text_translation", "auto")
        env.config.set("triggers", "run_lemma_base_translation", "auto")
        env.config.set("triggers", "run_lemma_enrichment", "manual")
        env.seed(zid, rows, text="Private source sentence.", text_mode="single")
        before_words = env.adapter.db.get_words_by_session(zid)
        with env.adapter.db.get_connection() as conn:
            conn.execute("ALTER TABLE sentences RENAME TO sentences_offline;")
        ch = env.subscribe(zid)
        import sqlite3
        with pytest.raises(sqlite3.OperationalError):
            env.arbiter.enrichment_queue._execute_progressive_task(
                zid, env.arbiter, language="de", target_lang="ru", text_mode="single", skip_intellifiller=True
            )
        events_out = _drain(ch)
        assert env.trans_twin.requests == [], (
            f"Provider must not run on failed sentence read: {env.trans_twin.requests}"
        )
        assert not any(
            ev.get("status") == "success"
            for ev in events_out
            if ev.get("stage") in ("translated_text", "translated", "finished")
        ), events_out
        text_evts = [ev for ev in events_out if ev.get("stage") == "translated_text"]
        assert text_evts, events_out
        t_ev = text_evts[-1]
        assert t_ev["status"] == "failed"
        assert t_ev["text_translation_failed"] is True
        err = t_ev["error"]
        assert err["code"] == "QUERY_FAILED"
        assert "Private source sentence" not in err["message"]
        assert "sentences_offline" not in err["message"]
        assert err["details"]["error_class"]
        fin_evts = [ev for ev in events_out if ev.get("stage") == "finished"]
        assert fin_evts and fin_evts[-1]["status"] == "failed", events_out
        assert env.adapter.db.get_worker_status(zid)["worker_status"] == "failed"
        assert env.adapter.db.get_words_by_session(zid) == before_words


def test_task_5_6_zero_row_sqlite_and_tsv_progressive_retain_documented_behavior(tmp_path: Path):
    """Task 5.6: Genuine zero-row SQLite sentence reads and TSV backend still run normally."""
    zid_sq = "20261220190902"
    with _reword_world(tmp_path / "sq", backend="sqlite", provider="google", seed_default=False) as env:
        env.config.set("triggers", "run_text_translation", "auto")
        env.config.set("triggers", "run_lemma_base_translation", "auto")
        env.config.set("triggers", "run_lemma_enrichment", "manual")
        env.seed(
            zid_sq,
            [["0", "Haus", "Haus", "house", "1", "Haus.", "", "", "", "0"]],
            text="Haus.",
            text_mode="single",
        )
        with env.adapter.db.get_connection() as conn:
            conn.execute("DELETE FROM sentences WHERE session_zid = ?;", (zid_sq,))
        ch = env.subscribe(zid_sq)
        env.arbiter.enrichment_queue._execute_progressive_task(
            zid_sq, env.arbiter, language="de", target_lang="ru", text_mode="single", skip_intellifiller=True
        )
        assert env.trans_twin.requests, "Genuine zero-row SQLite read should still allow text translation"
        zero_evts = _drain(ch)
        assert not any(
            (ev.get("error") or {}).get("code") == "QUERY_FAILED" for ev in zero_evts
        ), zero_evts

    zid_tsv = "20261220190903"
    with _reword_world(tmp_path / "tsv", backend="tsv", provider="google", seed_default=False) as env:
        env.config.set("triggers", "run_text_translation", "auto")
        env.config.set("triggers", "run_lemma_base_translation", "auto")
        env.config.set("triggers", "run_lemma_enrichment", "manual")
        env.seed(
            zid_tsv,
            [["0", "Haus", "Haus", "house", "1", "Haus.", "", "", "", "0"]],
            text="Haus.",
            text_mode="single",
        )
        ch = env.subscribe(zid_tsv)
        env.arbiter.enrichment_queue._execute_progressive_task(
            zid_tsv, env.arbiter, language="de", target_lang="ru", text_mode="single", skip_intellifiller=True
        )
        assert any(ev.get("stage") == "finished" and ev.get("status") == "success" for ev in _drain(ch))


# =============================================================================
# Step 7.19 Phase 5 Task 5.8 (G7): Reclassified Boundary/Static Controls
# =============================================================================


def test_alignment_patch_translation_rows_real_92col_dual_and_single_destination():
    """UC-02/F7: Real 92-col anki-mapping.ini keeps main and padded columns distinct and avoids single-col clobber."""
    mapping_path = Path(__file__).resolve().parents[2] / "anki-mapping.ini"
    mapping = desk.load_anki_mapping(mapping_path)
    headers = list(mapping["fields"].keys())
    assert len(headers) == 92
    assert "SentenceDestination" in headers
    assert "SentenceDestination2" in headers

    roles = desk.get_role_fields(mapping, headers)
    assert roles["sentence_destination"] == "SentenceDestination2"

    idx_col = headers.index("SentenceSourceIndex")
    dst_col = headers.index("SentenceDestination")
    dst2_col = headers.index("SentenceDestination2")
    assert alignment.resolve_destination_columns(headers, roles) == (dst_col, dst2_col)
    assert alignment.resolve_destination_columns(
        ["SentenceSourceIndex", "SentenceDestination2"],
        {"sentence_destination": "SentenceDestination2"},
    ) == (1, None)
    assert alignment.resolve_destination_columns(
        ["SentenceSourceIndex", "SentenceDestination", "CustomDest2"],
        {"sentence_destination": "SentenceDestination", "sentence_destination2": "CustomDest2"},
    ) == (1, 2)
    assert alignment.resolve_destination_columns(
        ["SentenceSourceIndex", "CustomDest"],
        {"sentence_destination": "CustomDest"},
    ) == (1, None)

    rows = []
    for sent_idx, stale_main, stale_pad in (
        ("1", "StaleMain1", "StalePad1"),
        ("2", "StaleMain2", "StalePad2"),
    ):
        row = [""] * len(headers)
        row[idx_col] = sent_idx
        row[dst_col] = stale_main
        row[dst2_col] = stale_pad
        rows.append(row)

    patched = alignment.patch_translation_rows(
        rows,
        headers,
        roles,
        {1: "MainOne", 2: "MainTwo"},
        {1: "PadOne", 2: "PadTwo"},
    )
    assert [r[dst_col] for r in patched] == ["MainOne", "MainTwo"]
    assert [r[dst2_col] for r in patched] == ["PadOne", "PadTwo"]

    partial = alignment.patch_translation_rows(
        rows,
        headers,
        roles,
        {1: "MainOne", 2: "MainTwo"},
        {1: "PadOne"},
    )
    assert [r[dst_col] for r in partial] == ["MainOne", "MainTwo"]
    assert [r[dst2_col] for r in partial] == ["PadOne", "StalePad2"]

    single_sd2 = alignment.patch_translation_rows(
        [["1", "Old1"], ["2", "Old2"]],
        ["SentenceSourceIndex", "SentenceDestination2"],
        {"sentence_destination": "SentenceDestination2"},
        {1: "Main1", 2: "Main2"},
        {1: "Pad1", 2: "Pad2"},
    )
    assert single_sd2 == [["1", "Main1"], ["2", "Main2"]]

    single_custom = alignment.patch_translation_rows(
        [["1", "Old1"]],
        ["SentenceSourceIndex", "CustomDest"],
        {"sentence_destination": "CustomDest"},
        {1: "Main1"},
        {1: "Pad1"},
    )
    assert single_custom == [["1", "Main1"]]


def _run_update_js_probe(expression: str, payload: object) -> object:
    script = (
        "const fs=require('fs'),vm=require('vm'),ctx={window:{},console:console};"
        "vm.runInNewContext(fs.readFileSync('web/js/features/update.js','utf8'),ctx);"
        "const input=JSON.parse(process.argv[1]);"
        f"Promise.resolve(({expression})(ctx.window.UpdateOperation,input))"
        ".then(out=>process.stdout.write(JSON.stringify(out)))"
        ".catch(err=>{process.stderr.write(String(err&&err.stack||err));process.exit(2);});"
    )
    proc = subprocess.run(
        ["node", "-e", script, json.dumps(payload)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return json.loads(proc.stdout)


def test_f6_update_js_affirmative_evidence_matrix_and_cc_ceiling():
    """Task 5.1/5.2/5.3: UpdateOperation rejects incomplete, malformed, vanished, stale, and unapplied evidence."""
    base_origin = {"session": "20261220190001"}
    good_cov = {
        "version": 1,
        "available": True,
        "session_zid": base_origin["session"],
        "revision": 2,
        "truncated": False,
        "sentences": [{"sentence_index": 1, "state": "complete"}],
        "lemmas": [
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "der"},
        ],
    }
    good_work = {"text": {"state": "complete", "sentence_indices": []}, "lemmas": []}

    # 1. targets(null) preserves exact public shape {text, lemmas}.
    targets_res = _run_update_js_probe(
        "(op) => { const r = op.targets(null); return {keys: Object.keys(r), value: r}; }",
        {},
    )
    assert targets_res == {"keys": ["text", "lemmas"], "value": {"text": False, "lemmas": []}}

    # 2. Malformed unresolved_work shapes must throw in targets() instead of returning silent success.
    bad_works = [
        {"text": {}, "lemmas": []},
        {"text": {"state": "failed", "sentence_indices": []}, "lemmas": []},
        {"text": {"state": "missing", "sentence_indices": []}, "lemmas": []},
        {"text": {"state": "complete", "sentence_indices": [1]}, "lemmas": []},
        {"text": {"state": "failed", "sentence_indices": [1], "buckets": "bad"}, "lemmas": []},
        {"text": {"state": "failed", "sentence_indices": [1], "buckets": {"bogus": [1]}}, "lemmas": []},
        {"text": {"state": "failed", "sentence_indices": [1], "buckets": {"failed": "not-arr"}}, "lemmas": []},
        {"text": {"state": "failed", "sentence_indices": [1], "buckets": {"failed": [0]}}, "lemmas": []},
        {"text": {"state": "failed", "sentence_indices": [1], "buckets": {"failed": [1], "missing": [1]}},
         "lemmas": []},
        {"text": {"state": "failed", "sentence_indices": [1], "buckets": {"failed": [2]}}, "lemmas": []},
    ]
    for bad in bad_works:
        threw = _run_update_js_probe(
            "(op, w) => { try { op.targets(w); return false; } catch (e) { return true; } }",
            bad,
        )
        assert threw is True, f"Expected targets() to reject malformed work: {bad}"

    # 3. evaluateRecoverySettlement requires affirmative coverage & valid work after recovery.
    req_text = {
        "text": True,
        "textIndices": [1],
        "lemmas": [{"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "in"}],
        "revision": 1,
    }
    settlement_cases = [
        # Valid affirmative proof succeeds.
        ({"unresolved_work": good_work, "work_coverage": good_cov}, "succeeded"),
        # Empty text object after recovery -> unknown.
        ({"unresolved_work": {"text": {}, "lemmas": []}, "work_coverage": good_cov}, "unknown"),
        # Failed text without indices -> unknown.
        (
            {"unresolved_work": {"text": {"state": "failed", "sentence_indices": []}, "lemmas": []},
             "work_coverage": good_cov},
            "unknown",
        ),
        # Unknown text with empty lemmas -> unknown.
        (
            {"unresolved_work": {"text": {"state": "unknown", "sentence_indices": []}, "lemmas": []},
             "work_coverage": good_cov},
            "unknown",
        ),
        # Absent work_coverage -> unknown (cannot certify vanished targets).
        ({"unresolved_work": good_work}, "unknown"),
        # Unavailable coverage -> unknown.
        ({"unresolved_work": good_work, "work_coverage": dict(good_cov, available=False)}, "unknown"),
        # Wrong coverage version -> unknown.
        ({"unresolved_work": good_work, "work_coverage": dict(good_cov, version=2)}, "unknown"),
        # Wrong session origin in coverage -> unknown.
        ({"unresolved_work": good_work, "work_coverage": dict(good_cov, session_zid="99999999999999")}, "unknown"),
        # Stale revision in coverage -> unknown.
        ({"unresolved_work": good_work, "work_coverage": dict(good_cov, revision=0)}, "unknown"),
        # Vanished sentence target (omitted from coverage) -> unknown.
        ({"unresolved_work": good_work, "work_coverage": dict(good_cov, sentences=[])}, "unknown"),
        # Vanished lemma target (only contraction sibling 'der' present) -> unknown.
        (
            {
                "unresolved_work": good_work,
                "work_coverage": dict(
                    good_cov,
                    lemmas=[{"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "der"}],
                ),
            },
            "unknown",
        ),
        # Missing target_lemma in coverage cannot satisfy named 'in'.
        (
            {
                "unresolved_work": good_work,
                "work_coverage": dict(
                    good_cov,
                    lemmas=[{"sentence_idx": 1, "token_order": 0, "state": "complete"}],
                ),
            },
            "unknown",
        ),
        # Truncated coverage missing the requested target -> unknown.
        (
            {
                "unresolved_work": good_work,
                "work_coverage": dict(good_cov, truncated=True, lemmas=[]),
            },
            "unknown",
        ),
    ]
    for payload, expected_phase in settlement_cases:
        res = _run_update_js_probe(
            """(op, inp) => op.evaluateRecoverySettlement(
                [{kind: 'text', status: 'succeeded', message: ''}, {kind: 'words', status: 'succeeded', message: ''}],
                inp.req,
                {payload: inp.payload, error: null, errorText: '', applyError: null, applyErrorText: ''},
                inp.origin
            )""",
            {"req": req_text, "payload": payload, "origin": base_origin},
        )
        assert res["phase"] == expected_phase, (payload, res)
        if expected_phase != "succeeded":
            assert res["message"] != "Session updated", (payload, res)

    # 4. Absent unresolved_work on initial read refreshes with unknown status & zero mutations.
    absent_init = _run_update_js_probe(
        """async (op, origin) => {
            const notes = [];
            let calls = {text: 0, words: 0};
            const mgr = op.create({
                origin: () => origin,
                current: () => true,
                save: async () => {},
                read: async () => ({ok: true, data: {data: {
                    session_zid: origin.session, stage: 'finished', translatedText: 'ok'
                }}}),
                apply: () => true,
                text: async () => { calls.text++; return {status: 'succeeded'}; },
                words: async () => { calls.words++; return {status: 'succeeded'}; },
                project: () => {},
                error: e => String(e && e.message || e),
                notify: (msg, kind) => notes.push({msg, kind}),
            });
            await mgr.submit();
            return {state: mgr.snapshot(), notes, calls};
        }""",
        base_origin,
    )
    assert absent_init["calls"] == {"text": 0, "words": 0}
    assert absent_init["state"]["phase"] == "refreshed"
    assert "unknown" in absent_init["state"]["message"].lower()
    assert all(n["msg"] != "Session updated" for n in absent_init["notes"])

    # 5. Ignored stream (apply returns false) and thrown projection settle as saved_view_failed after commit.
    for apply_mode in ("false", "throw"):
        apply_body = "() => false" if apply_mode == "false" else "() => { throw new Error('DOM projection boom'); }"
        proj_res = _run_update_js_probe(
            f"""async (op, inp) => {{
                let readCount = 0;
                const notes = [];
                const mgr = op.create({{
                    origin: () => inp.origin,
                    current: () => true,
                    save: async () => {{}},
                    read: async () => {{
                        readCount++;
                        if (readCount === 1) {{
                            return {{ok: true, data: {{data: {{
                                session_zid: inp.origin.session, stage: 'finished', translatedText: 'old',
                                unresolved_work: {{text: {{state: 'failed', sentence_indices: [1]}}, lemmas: []}},
                                work_coverage: Object.assign({{}}, inp.cov, {{
                                    revision: 1, sentences: [{{sentence_index: 1, state: 'failed'}}]
                                }}),
                            }}}}}};
                        }}
                        return {{ok: true, data: {{data: {{
                            session_zid: inp.origin.session, stage: 'finished', translatedText: 'new',
                            unresolved_work: {{text: {{state: 'complete', sentence_indices: []}}, lemmas: []}},
                            work_coverage: inp.cov,
                        }}}}}};
                    }},
                    apply: (data) => readCount === 1 ? true : ({apply_body})(),
                    text: async () => ({{status: 'succeeded', message: ''}}),
                    words: async () => ({{status: 'succeeded', message: ''}}),
                    project: () => {{}},
                    error: e => String(e && e.message || e),
                    notify: (msg, kind) => notes.push({{msg, kind}}),
                }});
                await mgr.submit();
                return {{state: mgr.snapshot(), notes}};
            }}""",
            {"origin": base_origin, "cov": good_cov},
        )
        assert proj_res["state"]["phase"] == "saved_view_failed", (apply_mode, proj_res)
        assert all(n["msg"] != "Session updated" for n in proj_res["notes"])

    # 6. Mixed/skipped/refused outcome phases stay distinct.
    for cmd_statuses, expected_phase in (
        ([{"kind": "text", "status": "skipped", "message": "skip"}], "skipped"),
        ([{"kind": "text", "status": "refused", "message": "refused"}], "refused"),
        (
            [
                {"kind": "text", "status": "succeeded", "message": ""},
                {"kind": "words", "status": "failed", "message": "boom"},
            ],
            "partial",
        ),
        (
            [
                {"kind": "text", "status": "succeeded", "message": ""},
                {"kind": "words", "status": "skipped", "message": "skip"},
            ],
            "partial",
        ),
    ):
        mixed = _run_update_js_probe(
            """(op, inp) => op.evaluateRecoverySettlement(
                inp.outcomes,
                inp.req,
                {
                    payload: {unresolved_work: inp.work, work_coverage: inp.cov},
                    error: null,
                    errorText: '',
                    applyError: null,
                    applyErrorText: ''
                },
                inp.origin
            )""",
            {"outcomes": cmd_statuses, "req": req_text, "work": good_work, "cov": good_cov, "origin": base_origin},
        )
        assert mixed["phase"] == expected_phase, (cmd_statuses, mixed)

    # 6b. Bounded single fresh retry on StaleStatusRead (SSE echo during read/readback); persistent/other errors fail.
    stale_probe = _run_update_js_probe(
        """async (op, inp) => {
            function makeResp(state, rev) {
                const text = state === 'failed'
                    ? {state: 'failed', sentence_indices: [1]}
                    : {state: 'complete', sentence_indices: []};
                return {ok: true, data: {data: {
                    session_zid: inp.zid, stage: 'finished',
                    unresolved_work: {text, lemmas: []},
                    work_coverage: {
                        version: 1, available: true, truncated: false,
                        session_zid: inp.zid, revision: rev,
                        sentences: [{sentence_index: 1, state}], lemmas: [],
                    },
                }}};
            }
            function staleErr() {
                const e = new Error('Status read superseded by a save or session change');
                e.name = 'StaleStatusRead';
                return e;
            }
            async function runCase(readBehaviors) {
                let reads = 0;
                let retexts = 0;
                const mgr = op.create({
                    origin: () => ({session: inp.zid}),
                    current: () => true,
                    save: async () => {},
                    read: async () => {
                        const fn = readBehaviors[reads++];
                        return fn();
                    },
                    apply: () => true,
                    text: async () => { retexts++; return {status: 'succeeded'}; },
                    words: async () => ({status: 'succeeded'}),
                    project: () => {},
                    error: e => String(e && e.message || e),
                    notify: () => {},
                });
                await mgr.submit();
                return {phase: mgr.snapshot().phase, reads, retexts};
            }
            return {
                after_single_stale: await runCase([
                    () => makeResp('failed', 1),
                    () => { throw staleErr(); },
                    () => makeResp('complete', 2),
                ]),
                after_double_stale: await runCase([
                    () => makeResp('failed', 1),
                    () => { throw staleErr(); },
                    () => { throw staleErr(); },
                ]),
                initial_single_stale: await runCase([
                    () => { throw staleErr(); },
                    () => makeResp('complete', 1),
                ]),
                after_real_error: await runCase([
                    () => makeResp('failed', 1),
                    () => { throw new Error('HTTP 500'); },
                ]),
            };
        }""",
        {"zid": "20261225193001"},
    )
    assert stale_probe == {
        "after_single_stale": {"phase": "succeeded", "reads": 3, "retexts": 1},
        "after_double_stale": {"phase": "failed", "reads": 3, "retexts": 1},
        "initial_single_stale": {"phase": "succeeded", "reads": 2, "retexts": 0},
        "after_real_error": {"phase": "failed", "reads": 2, "retexts": 1},
    }

    # 7. Every function in web/js/features/update.js stays at CC <= 7 and pure (no browser I/O globals).
    update_src = Path("web/js/features/update.js").read_text(encoding="utf-8")
    assert not re.search(r"\b(?:fetch|document|localStorage|sessionStorage)\b", update_src)
    from tests.test_preference_js_structure import function_body

    func_names = [
        name
        for name in re.findall(r"\bfunction\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", update_src)
        if name != "create"  # closure factory whose inner functions are each measured below
    ]
    assert func_names
    scores = {
        name: 1 + len(re.findall(r"\b(?:if|for|while|case|catch)\b|&&|\|\||\?", function_body(update_src, name)))
        for name in func_names
    }
    assert max(scores.values()) <= 7, scores


def test_phase5_f6_producer_and_update_js_typed_unique_evidence_negative_controls():
    """Phase 5 Tasks 5.1/5.2: Producer and update.js reject duplicate, contradictory, coerced, and unsafe inputs."""
    origin = {"session": "20261221510001"}

    # 1. Producer coordinate strictness (zero token_order & canonical decimals accepted; coercion rejected)
    assert unresolved.coordinate(0, 0) == 0
    assert unresolved.coordinate("0", 0) == 0
    assert unresolved.coordinate(1, 1) == 1
    assert unresolved.coordinate("42", 0) == 42
    bad_coords = [
        True, False, None, [1], {}, "", " ", " 1 ", "+1", "-1", "01",
        "0x1", "1e2", "1.0", 1.5, "\u0661", unresolved.MAX_COORD_INT + 1,
    ]
    for bad in bad_coords:
        with pytest.raises(ValueError):
            unresolved.coordinate(bad, 0)

    # 2. Producer duplicate rejection (sentences & lemmas) while keeping contraction siblings valid
    with pytest.raises(ValueError, match="Duplicate sentence"):
        unresolved.sentence_states([
            {"sentence_index": 1, "sentence_destination": "ok", "text_provenance": "live:google"},
            {"sentence_index": 1, "sentence_destination": "[FAILED]", "text_provenance": ""},
        ])
    dup_headers = ["TokenOrder", "SentenceSourceIndex", "WordSource", "WordDestination"]
    with pytest.raises(ValueError, match="Duplicate occurrence"):
        unresolved.lemma_work(
            dup_headers,
            [["0", "1", "Haus", "[FAILED]"], ["0", "1", "haus", "[FAILED]"]],
            {},
            {},
        )
    with pytest.raises(ValueError, match="Duplicate occurrence"):
        unresolved.lemma_coverage(
            dup_headers,
            [["0", "1", "Haus", "dom"], ["0", "1", "haus", "[FAILED]"]],
            {},
            {0: "live:google"},
            False,
        )
    # Distinct contraction siblings at token_order=0 are permitted
    cov_ok = unresolved.project_work_coverage(
        {
            "session": {"worker_status": "finished"},
            "sentences": [{"sentence_index": 1, "sentence_destination": "ok", "text_provenance": "live:google"}],
            "headers": dup_headers,
            "data_rows": [["0", "1", "in", "v"], ["0", "1", "der", "art"]],
            "row_provenances": {0: "live:google", 1: "live:google"},
        },
        {},
    )
    assert len(cov_ok["lemmas"]) == 2

    # 3. Producer validate_work_envelope positive & negative controls
    valid_work = {"text": {"state": "complete", "sentence_indices": []}, "lemmas": []}
    valid_cov = {
        "version": 1,
        "available": True,
        "truncated": False,
        "session_zid": origin["session"],
        "sentences": [{"sentence_index": 1, "state": "complete"}],
        "lemmas": [
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "der"},
        ],
    }
    parsed = unresolved.validate_work_envelope(valid_work, valid_cov, session_zid=origin["session"])
    assert parsed["revision"] is None
    assert parsed["sentences_by_idx"] == {1: "complete"}

    bad_envelopes = [
        (valid_work, dict(valid_cov, sentences=[
            {"sentence_index": 1, "state": "complete"}, {"sentence_index": 1, "state": "failed"},
        ])),
        (valid_work, dict(valid_cov, sentences=[
            {"sentence_index": 1, "state": "failed"}, {"sentence_index": 1, "state": "complete"},
        ])),
        (valid_work, dict(valid_cov, sentences=[
            {"sentence_index": 1, "state": "complete"}, {"sentence_index": 1, "state": "complete"},
        ])),
        (valid_work, dict(valid_cov, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "IN"},
        ])),
        (valid_work, dict(valid_cov, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
        ])),
        (valid_work, dict(valid_cov, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
        ])),
        (valid_work, dict(valid_cov, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": ""},
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "der"},
        ])),
        (valid_work, dict(valid_cov, revision="0x1")),
        (valid_work, dict(valid_cov, revision=True)),
        (valid_work, dict(valid_cov, revision=(1 << 53))),
        (valid_work, dict(valid_cov, session_zid="99999999999999")),
        ({"text": {"state": "failed", "sentence_indices": [1], "buckets": {"bad": [1]}}, "lemmas": []}, valid_cov),
        ({"text": {"state": "complete", "sentence_indices": []}, "lemmas": []},
         dict(valid_cov, sentences=[{"sentence_index": 1, "state": "failed"}])),
        ({"text": {"state": "failed", "sentence_indices": [1]}, "lemmas": []}, valid_cov),
    ]
    for bw, bc in bad_envelopes:
        with pytest.raises(ValueError):
            unresolved.validate_work_envelope(bw, bc, session_zid=origin["session"])

    # 4. JS initial-dispatch negative controls (0 mutations, never 'Session updated')
    js_bad_initial = [
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": [[1]]}, "lemmas": []}},
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": [True]}, "lemmas": []}},
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": [{}]}, "lemmas": []}},
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": [""]}, "lemmas": []}},
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": [" 1 "]}, "lemmas": []}},
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": ["+1"]}, "lemmas": []}},
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": ["01"]}, "lemmas": []}},
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": ["0x1"]}, "lemmas": []}},
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": ["1e2"]}, "lemmas": []}},
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": ["1.0"]}, "lemmas": []}},
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": [2147483648]}, "lemmas": []}},
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": [1], "buckets": {"bogus": [1]}},
                             "lemmas": []}},
        {"unresolved_work": dict(valid_work, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "in"},
        ])},
        {"unresolved_work": dict(valid_work, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": ""},
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "der"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision="0x1")},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=9007199254740993)},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=[1])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision="1e2")},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, session_zid="99999999999999")},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, sentences=[
            {"sentence_index": 1, "state": "complete"}, {"sentence_index": 1, "state": "failed"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, sentences=[
            {"sentence_index": 1, "state": "failed"}, {"sentence_index": 1, "state": "complete"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, sentences=[
            {"sentence_index": 1, "state": "complete"}, {"sentence_index": 1, "state": "complete"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "in"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
        ])},
        {"unresolved_work": valid_work,
         "work_coverage": dict(valid_cov, sentences=[{"sentence_index": 1, "state": "failed"}])},
    ]
    for bad_payload in js_bad_initial:
        res = _run_update_js_probe(
            """async (op, inp) => {
                let calls = {text: 0, words: 0};
                const notes = [];
                const data = Object.assign({session_zid: inp.origin.session, stage: 'finished', translatedText: 'x'},
                    inp.payload);
                const mgr = op.create({
                    origin: () => inp.origin,
                    current: () => true,
                    save: async () => {},
                    read: async () => ({ok: true, data: {data}}),
                    apply: () => true,
                    text: async () => { calls.text++; return {status: 'succeeded'}; },
                    words: async () => { calls.words++; return {status: 'succeeded'}; },
                    project: () => {},
                    error: e => String(e && e.message || e),
                    notify: (msg, kind) => notes.push({msg, kind}),
                });
                await mgr.submit();
                return {phase: mgr.snapshot().phase, calls, notes};
            }""",
            {"origin": origin, "payload": bad_payload},
        )
        assert res["calls"] == {"text": 0, "words": 0}, (bad_payload, res)
        assert res["phase"] == "failed", (bad_payload, res)
        assert all(n["msg"] != "Session updated" for n in res["notes"]), (bad_payload, res)

    # 5. JS settlement negative controls & positive controls (canonical strings, zero token_order, absent rev)
    req = {
        "text": True,
        "textIndices": [1],
        "lemmas": [{"sentence_idx": "1", "token_order": "0", "state": "failed", "target_lemma": "in"}],
        "revision": 1,
    }
    js_bad_settlement = [
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=2, sentences=[
            {"sentence_index": 1, "state": "complete"}, {"sentence_index": 1, "state": "failed"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=2, sentences=[
            {"sentence_index": 1, "state": "failed"}, {"sentence_index": 1, "state": "complete"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=2, sentences=[
            {"sentence_index": 1, "state": "complete"}, {"sentence_index": 1, "state": "complete"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=2, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "IN"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=2, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=2, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision="0x2")},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=9007199254740993)},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=2, sentences=[
            {"sentence_index": "01", "state": "complete"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=2, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "der"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=2, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": ""},
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "der"},
        ])},
    ]
    for bad_after in js_bad_settlement:
        settled = _run_update_js_probe(
            """(op, inp) => op.evaluateRecoverySettlement(
                [{kind: 'text', status: 'succeeded', message: ''}, {kind: 'words', status: 'succeeded', message: ''}],
                inp.req,
                {payload: inp.payload, error: null, errorText: '', applyError: null, applyErrorText: ''},
                inp.origin
            )""",
            {"req": req, "payload": bad_after, "origin": origin},
        )
        assert settled["phase"] == "unknown", (bad_after, settled)
        assert settled["message"] != "Session updated"

    # Positive control: canonical decimal strings + token_order="0" + optional absent revision succeed cleanly
    pos_cov = dict(
        valid_cov,
        sentences=[{"sentence_index": "1", "state": "complete"}],
        lemmas=[
            {"sentence_idx": "1", "token_order": "0", "state": "complete", "target_lemma": "in"},
            {"sentence_idx": "1", "token_order": "0", "state": "complete", "target_lemma": "der"},
        ],
    )
    req_no_rev = {"text": True, "textIndices": [1], "lemmas": [
        {"sentence_idx": "1", "token_order": "0", "state": "failed", "target_lemma": "in"}
    ]}
    ok_res = _run_update_js_probe(
        """(op, inp) => op.evaluateRecoverySettlement(
            [{kind: 'text', status: 'succeeded', message: ''}, {kind: 'words', status: 'succeeded', message: ''}],
            inp.req,
            {payload: inp.payload, error: null, errorText: '', applyError: null, applyErrorText: ''},
            inp.origin
        )""",
        {"req": req_no_rev, "payload": {"unresolved_work": valid_work, "work_coverage": pos_cov}, "origin": origin},
    )
    assert ok_res == {"phase": "succeeded", "message": "Session updated", "toastKind": "success"}


def test_option_a_f6_strict_work_coverage_and_js_parity():
    """Option A F6: bucket precedence, reverse checks, non-truncated completeness, DOM safety, refresh fence."""
    origin = {"session": "20261222110010"}
    base_cov = {
        "version": 1,
        "available": True,
        "truncated": False,
        "session_zid": origin["session"],
        "revision": 2,
        "sentences": [
            {"sentence_index": 1, "state": "complete"},
            {"sentence_index": 2, "state": "complete"},
        ],
        "lemmas": [],
    }

    # 1. Bucket precedence, reverse sentence contradiction, non-truncated completeness, and blank-lemma collision
    bad_pairs = [
        # Violates bucket precedence (failed > missing > unknown)
        (
            {
                "text": {"state": "missing", "sentence_indices": [1, 2], "buckets": {"failed": [1], "missing": [2]}},
                "lemmas": [],
            },
            dict(base_cov, sentences=[
                {"sentence_index": 1, "state": "failed"}, {"sentence_index": 2, "state": "missing"}
            ]),
        ),
        # Reverse sentence contradiction: sentence 2 is failed in coverage but absent from unresolved_work
        (
            {"text": {"state": "missing", "sentence_indices": [1]}, "lemmas": []},
            dict(base_cov, sentences=[
                {"sentence_index": 1, "state": "missing"}, {"sentence_index": 2, "state": "failed"}
            ]),
        ),
        # Non-truncated coverage omits unknown sentence index
        (
            {"text": {"state": "unknown", "sentence_indices": [2]}, "lemmas": []},
            dict(base_cov, sentences=[{"sentence_index": 1, "state": "complete"}]),
        ),
        # Unknown with empty sentence_indices contradicts non-empty coverage
        (
            {"text": {"state": "unknown", "sentence_indices": []}, "lemmas": []},
            base_cov,
        ),
        # Initial non-actionable pending contradiction
        (
            {"text": {"state": "pending", "sentence_indices": [1]}, "lemmas": []},
            base_cov,
        ),
    ]
    for work, cov in bad_pairs:
        with pytest.raises(ValueError):
            unresolved.validate_work_envelope(work, cov, session_zid=origin["session"])
        js_res = _run_update_js_probe(
            """async (op, inp) => {
                let applied = 0;
                const mgr = op.create({
                    origin: () => inp.origin,
                    current: () => true,
                    save: async () => {},
                    read: async () => ({ok: true, data: {data: {
                        session_zid: inp.origin.session, stage: 'finished', translatedText: 't',
                        unresolved_work: inp.work, work_coverage: inp.cov,
                    }}}),
                    apply: () => { applied++; return true; },
                    text: async () => ({status: 'succeeded'}),
                    words: async () => ({status: 'succeeded'}),
                    project: () => {},
                    error: e => String(e && e.message || e),
                    notify: () => {},
                });
                await mgr.submit();
                return {phase: mgr.snapshot().phase, applied};
            }""",
            {"origin": origin, "work": work, "cov": cov},
        )
        assert js_res["phase"] == "failed", (work, cov, js_res)
        assert js_res["applied"] == 0, f"Invalid envelope mutated DOM before rejection: {work}"

    # 2. lemma_work detects blank-lemma collision against complete sibling at same (sentence_idx, token_order)
    with pytest.raises(ValueError, match="Ambiguous blank"):
        unresolved.lemma_work(
            ["TokenOrder", "SentenceSourceIndex", "WordSource", "WordDestination"],
            [["0", "1", "Haus", "dom"], ["0", "1", "", "[FAILED]"]],
            {},
            {0: "live:google"},
        )

    # 3. Settlement ignores unrelated unknown sentence index when requested sentence 1 is affirmatively complete
    unrelated_unk = _run_update_js_probe(
        """(op, inp) => op.evaluateRecoverySettlement(
            [{kind: 'text', status: 'succeeded', message: ''}],
            {text: true, textIndices: [1], lemmas: [], revision: 1},
            {
                payload: {
                    unresolved_work: {
                        text: {state: 'unknown', sentence_indices: [2], buckets: {unknown: [2]}},
                        lemmas: [],
                    },
                    work_coverage: {
                        version: 1, available: true, truncated: false,
                        session_zid: inp.origin.session, revision: 2,
                        sentences: [
                            {sentence_index: 1, state: 'complete'},
                            {sentence_index: 2, state: 'unknown'},
                        ],
                        lemmas: [],
                    },
                },
                error: null, errorText: '', applyError: null, applyErrorText: ''
            },
            inp.origin
        )""",
        {"origin": origin},
    )
    assert unrelated_unk["phase"] == "succeeded", unrelated_unk

    # 4. refresh() is fenced while submit() is busy
    refresh_guard = _run_update_js_probe(
        """async (op, origin) => {
            let saveCalls = 0;
            let releaseSave;
            const saveGate = new Promise(r => { releaseSave = r; });
            const mgr = op.create({
                origin: () => origin,
                current: () => true,
                save: async () => { saveCalls++; if (saveCalls === 1) await saveGate; },
                read: async () => ({ok: true, data: {data: {
                    session_zid: origin.session, stage: 'finished', translatedText: 't',
                    unresolved_work: {text: {state: 'complete', sentence_indices: []}, lemmas: []},
                    work_coverage: {
                        version: 1, available: true, truncated: false,
                        session_zid: origin.session, revision: 1, sentences: [], lemmas: [],
                    },
                }}}),
                apply: () => true,
                text: async () => ({status: 'succeeded'}),
                words: async () => ({status: 'succeeded'}),
                project: () => {},
                error: e => String(e && e.message || e),
                notify: () => {},
            });
            const p1 = mgr.submit();
            const p2 = mgr.refresh();
            releaseSave();
            await Promise.all([p1, p2]);
            return {saveCalls, samePromise: p1 === p2};
        }""",
        origin,
    )
    assert refresh_guard == {"saveCalls": 1, "samePromise": True}


def test_step717_phase2_work_envelope_python_js_parity_and_refresh_race():
    """Step 7.17 Phase 2 Task 2.4: Python/JS work_coverage parity and refresh()-vs-submit() overwrite race."""
    origin = {"session": "20261223100001"}
    base_cov = {
        "version": 1,
        "available": True,
        "truncated": False,
        "session_zid": origin["session"],
        "revision": 2,
        "sentences": [{"sentence_index": 1, "state": "complete"}],
        "lemmas": [],
    }
    valid_work = {"text": {"state": "complete", "sentence_indices": []}, "lemmas": []}

    # 1. Parity negative controls: BOTH Python validate_work_envelope and JS UpdateOperation reject identically
    parity_bad_cases = [
        # Cross-list blank-lemma collision under truncated=True against multi-constituent contraction
        (
            "blank-lemma-vs-contraction-truncated",
            {
                "text": {"state": "complete", "sentence_indices": []},
                "lemmas": [{"sentence_idx": 1, "token_order": 0, "state": "missing"}],
            },
            dict(
                base_cov,
                truncated=True,
                lemmas=[
                    {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
                    {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "dem"},
                ],
            ),
        ),
        # Cross-list blank-lemma collision under truncated=True against single named constituent
        (
            "blank-lemma-vs-named-truncated",
            {
                "text": {"state": "complete", "sentence_indices": []},
                "lemmas": [{"sentence_idx": 1, "token_order": 0, "state": "missing"}],
            },
            dict(
                base_cov,
                truncated=True,
                lemmas=[{"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"}],
            ),
        ),
        # Complete text with available=True, truncated=False, sentences=[]
        (
            "complete-text-empty-sentences",
            valid_work,
            dict(base_cov, truncated=False, sentences=[]),
        ),
        # Required boolean truncated even when available=False (non-bool and missing)
        (
            "avail-false-bad-truncated-str",
            valid_work,
            {
                "version": 1, "available": False, "truncated": "false",
                "session_zid": origin["session"], "revision": 1, "sentences": [], "lemmas": [],
            },
        ),
        (
            "avail-false-missing-truncated",
            valid_work,
            {
                "version": 1, "available": False,
                "session_zid": origin["session"], "revision": 1, "sentences": [], "lemmas": [],
            },
        ),
        # Explicit null handling for buckets and revision
        (
            "null-buckets",
            {"text": {"state": "failed", "sentence_indices": [1], "buckets": None}, "lemmas": []},
            dict(base_cov, sentences=[{"sentence_index": 1, "state": "failed"}]),
        ),
        (
            "null-revision",
            valid_work,
            dict(base_cov, revision=None),
        ),
    ]
    for label, work, cov in parity_bad_cases:
        with pytest.raises(ValueError):
            unresolved.validate_work_envelope(work, cov, session_zid=origin["session"])
        js_res = _run_update_js_probe(
            """async (op, inp) => {
                let applied = 0;
                const mgr = op.create({
                    origin: () => inp.origin,
                    current: () => true,
                    save: async () => {},
                    read: async () => ({ok: true, data: {data: {
                        session_zid: inp.origin.session, stage: 'finished', translatedText: 't',
                        unresolved_work: inp.work, work_coverage: inp.cov,
                    }}}),
                    apply: () => { applied++; return true; },
                    text: async () => ({status: 'succeeded'}),
                    words: async () => ({status: 'succeeded'}),
                    project: () => {},
                    error: e => String(e && e.message || e),
                    notify: () => {},
                });
                await mgr.submit();
                return {phase: mgr.snapshot().phase, applied};
            }""",
            {"origin": origin, "work": work, "cov": cov},
        )
        assert js_res["phase"] == "failed" and js_res["applied"] == 0, (label, js_res)

    # Positive parity control: available=False with explicit boolean truncated=False is accepted by both
    unavail_cov = {
        "version": 1, "available": False, "truncated": False,
        "session_zid": origin["session"], "revision": 1, "sentences": [], "lemmas": [],
    }
    parsed_unavail = unresolved.validate_work_envelope(valid_work, unavail_cov, session_zid=origin["session"])
    assert parsed_unavail["revision"] == 1
    js_unavail = _run_update_js_probe(
        """async (op, inp) => {
            let applied = 0;
            const mgr = op.create({
                origin: () => inp.origin,
                current: () => true,
                save: async () => {},
                read: async () => ({ok: true, data: {data: {
                    session_zid: inp.origin.session, stage: 'finished', translatedText: 't',
                    unresolved_work: inp.work, work_coverage: inp.cov,
                }}}),
                apply: () => { applied++; return true; },
                text: async () => ({status: 'succeeded'}),
                words: async () => ({status: 'succeeded'}),
                project: () => {},
                error: e => String(e && e.message || e),
                notify: () => {},
            });
            await mgr.submit();
            return {phase: mgr.snapshot().phase, applied};
        }""",
        {"origin": origin, "work": valid_work, "cov": unavail_cov},
    )
    assert js_unavail == {"phase": "succeeded", "applied": 1}

    # Positive parity control: running worker projects all coverage rows pending even when work.lemmas is empty
    pending_work = {"text": {"state": "pending", "sentence_indices": []}, "lemmas": []}
    pending_cov = {
        "version": 1, "available": True, "truncated": False,
        "session_zid": origin["session"], "revision": 2,
        "sentences": [{"sentence_index": 1, "state": "pending"}],
        "lemmas": [{"sentence_idx": 1, "token_order": 0, "state": "pending", "target_lemma": "der"}],
    }
    parsed_pending = unresolved.validate_work_envelope(pending_work, pending_cov, session_zid=origin["session"])
    assert parsed_pending["sentences_by_idx"] == {1: "pending"}
    js_pending = _run_update_js_probe(
        """async (op, inp) => {
            let applied = 0;
            const mgr = op.create({
                origin: () => inp.origin,
                current: () => true,
                save: async () => {},
                read: async () => ({ok: true, data: {data: {
                    session_zid: inp.origin.session, stage: 'translating', translatedText: 't',
                    unresolved_work: inp.work, work_coverage: inp.cov,
                }}}),
                apply: () => { applied++; return true; },
                text: async () => ({status: 'succeeded'}),
                words: async () => ({status: 'succeeded'}),
                project: () => {},
                error: e => String(e && e.message || e),
                notify: () => {},
            });
            await mgr.submit();
            return {phase: mgr.snapshot().phase, applied};
        }""",
        {"origin": origin, "work": pending_work, "cov": pending_cov},
    )
    assert js_pending == {"phase": "refreshed", "applied": 1}

    # 2. In-flight refresh() re-checks isRefreshBlocked() / sequence and never overwrites active submit()
    race_res = _run_update_js_probe(
        """async (op, origin) => {
            let releaseRefreshRead;
            const refreshReadGate = new Promise(r => { releaseRefreshRead = r; });
            let releaseTextCmd;
            const textCmdGate = new Promise(r => { releaseTextCmd = r; });
            let readCall = 0;
            const appliedTexts = [];
            const notices = [];
            const mgr = op.create({
                origin: () => origin,
                current: () => true,
                save: async () => {},
                read: async () => {
                    readCall++;
                    if (readCall === 1) {
                        await refreshReadGate;
                        return {ok: true, data: {data: {
                            session_zid: origin.session, stage: 'finished', translatedText: 'STALE-REFRESH',
                        }}};
                    }
                    if (readCall === 2) {
                        return {ok: true, data: {data: {
                            session_zid: origin.session, stage: 'finished', translatedText: 'SUBMIT-BEFORE',
                            unresolved_work: {text: {state: 'failed', sentence_indices: [1]}, lemmas: []},
                            work_coverage: {
                                version: 1, available: true, truncated: false,
                                session_zid: origin.session, revision: 1,
                                sentences: [{sentence_index: 1, state: 'failed'}], lemmas: [],
                            },
                        }}};
                    }
                    return {ok: true, data: {data: {
                        session_zid: origin.session, stage: 'finished', translatedText: 'SUBMIT-AFTER',
                        unresolved_work: {text: {state: 'complete', sentence_indices: []}, lemmas: []},
                        work_coverage: {
                            version: 1, available: true, truncated: false,
                            session_zid: origin.session, revision: 2,
                            sentences: [{sentence_index: 1, state: 'complete'}], lemmas: [],
                        },
                    }}};
                },
                apply: (d) => { appliedTexts.push(d.translatedText); return true; },
                text: async () => { await textCmdGate; return {status: 'succeeded'}; },
                words: async () => ({status: 'succeeded'}),
                project: () => {},
                error: e => String(e && e.message || e),
                notify: (msg, kind) => { notices.push([kind, msg]); },
            });
            const pRefresh = mgr.refresh();
            while (readCall < 1) await Promise.resolve();
            const pSubmit = mgr.submit();
            while (mgr.snapshot().phase !== 'recovering') await Promise.resolve();
            releaseRefreshRead();
            await pRefresh;
            const phaseDuringRecovery = mgr.snapshot().phase;
            releaseTextCmd();
            await pSubmit;
            return {phaseDuringRecovery, finalPhase: mgr.snapshot().phase, appliedTexts, notices};
        }""",
        origin,
    )
    assert race_res["phaseDuringRecovery"] == "recovering"
    assert race_res["finalPhase"] == "succeeded"
    assert "STALE-REFRESH" not in race_res["appliedTexts"]
    assert race_res["appliedTexts"] == ["SUBMIT-BEFORE", "SUBMIT-AFTER"]
    assert all("View refreshed" not in msg for _k, msg in race_res["notices"])


def test_step7_js_slices_behavioral_unit_contracts_via_node():
    """Exercise LemmaTable, TranslationView, translation-validation, and audio JS slices directly in Node."""
    repo_root = Path(__file__).resolve().parents[2]
    node_script = r"""
const fs = require('fs');
const vm = require('vm');
const root = process.argv[1];

const sandbox = {
  console,
  window: {},
  addEventListener: () => {},
  escapeHtml: s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'),
  AppState: { bootstrap: { ui_config: { audio_rmb_play: true, audio_rmb_source: 'lemma' } } },
  document: {
    addEventListener: () => {},
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
  },
  CSS: { escape: s => String(s) },
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.createContext(sandbox);

for (const rel of [
  'web/js/translation-validation.js',
  'web/js/components/LemmaTable.js',
  'web/js/components/TranslationView.js',
  'web/js/features/audio.js',
]) {
  vm.runInContext(fs.readFileSync(root + '/' + rel, 'utf8'), sandbox, { filename: rel });
}

const tv = sandbox.TranslationValidation;
const lf = sandbox.LemmaFormatters;
const tps = sandbox.TranslationProviderSync;
const ar = sandbox.DeskAudioResolver;

// 1. Ellipsis translations are NOT unfinished; bare legacy Translating... IS unfinished
const res = {
  ellipsisWait: tv.isUnfinishedTranslationText({}, 'Wait...'),
  ellipsisUsw: tv.isUnfinishedTranslationText({}, 'usw...'),
  legacyTranslating: tv.isUnfinishedTranslationText({}, 'Translating...'),
  skeletonMarkup: tv.isUnfinishedTranslationText('<span class="skeleton-loader">Loading</span>'),
  storedErr: tv.isUnfinishedTranslationText('[Translation Error: timeout]'),
  // 2. Unified RMB audio config resolver + DeskAudioResolver parity
  rmbCfgTrue: tv.resolveAudioRmbConfig(
    { AppState: { bootstrap: { ui_config: { audio_rmb_play: true, audio_rmb_source: 'lemma' } } } },
    false,
    'inflection'
  ),
  rmbCfgDefault: tv.resolveAudioRmbConfig({ AppState: { bootstrap: { ui_config: {} } } }, false, 'inflection'),
  audioResolverEnabled: ar.isRmbPlayEnabled(false),
  audioResolverSource: ar.effectiveRmbSource('inflection'),
  // 3. LemmaFormatters tooltips and Owner Decision 4A (zero cached:sqlite tooltip)
  provGoogle: lf.formatProvenanceTooltip('live:google'),
  provCachedSqlite: lf.formatProvenanceTooltip('cached:sqlite'),
  cellTooltipNone: lf.formatTranslationCellTooltip('дом', null),
  genderBadgeM: lf.formatGenderBadge('m'),
  genderBadgeF: lf.formatGenderBadge('f'),
  lemmaTooltipDe: lf.formatLemmaTooltip('Haus', 'n', 'de', 'n.'),
  // 4. TranslationView rewriteSkeletonMarkup handles both <span> and SSR <div> loaders
  rewriteSpan: tps.rewriteSkeletonMarkup(
    '<span class="skeleton-loader" data-skeleton-placeholder="true">Google translating...</span>',
    'Argos translating...',
    'argos'
  ),
  rewriteDiv: tps.rewriteSkeletonMarkup(
    '<div class="skeleton-loader" data-skeleton-placeholder="true">Google translating...</div>',
    'Argos translating...',
    'argos'
  ),
};
process.stdout.write(JSON.stringify(res));
"""
    proc = subprocess.run(
        ["node", "-e", node_script, str(repo_root)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["ellipsisWait"] is False
    assert data["ellipsisUsw"] is False
    assert data["legacyTranslating"] is True
    assert data["skeletonMarkup"] is True
    assert data["storedErr"] is True
    assert data["rmbCfgTrue"] == {"enabled": True, "source": "lemma"}
    assert data["rmbCfgDefault"] == {"enabled": False, "source": "inflection"}
    assert data["audioResolverEnabled"] is True
    assert data["audioResolverSource"] == "lemma"
    assert "Google" in data["provGoogle"]
    assert data["provCachedSqlite"] != "Loaded from session cache (SQLite)"
    assert data["cellTooltipNone"] == "дом"
    assert data["genderBadgeM"] == '<span class="kw-gender kw-gender-m">m</span>'
    assert data["genderBadgeF"] == '<span class="kw-gender kw-gender-f">f</span>'
    assert "das Haus" in data["lemmaTooltipDe"]
    assert "Argos translating..." in data["rewriteSpan"] and "<span" in data["rewriteSpan"]
    assert "Argos translating..." in data["rewriteDiv"] and "<div" in data["rewriteDiv"]


def test_step713_phase3_frontend_validation_watchdog_and_dom_contracts() -> None:
    """Step 7.13 Phase 3: verify provenance, failure settlement, title boundary, storage origin, and watchdog timers."""
    repo_root = Path(__file__).resolve().parents[2]
    node_script = r"""
const fs = require('fs');
const vm = require('vm');
const root = process.argv[1];

const listeners = {};
let timerSeq = 1;
const activeTimers = new Map();
function fakeSetTimeout(fn, delay) {
  const id = timerSeq++;
  activeTimers.set(id, { fn, delay, type: 'timeout' });
  return id;
}
function fakeClearTimeout(id) {
  activeTimers.delete(id);
}
function fakeSetInterval(fn, delay) {
  const id = timerSeq++;
  activeTimers.set(id, { fn, delay, type: 'interval' });
  return id;
}
function fakeClearInterval(id) {
  activeTimers.delete(id);
}

function makeAttrNode(attrs, text, children) {
  const map = Object.assign({}, attrs || {});
  const kids = children || [];
  const classes = new Set((map.class || '').split(/\s+/).filter(Boolean));
  return {
    textContent: text || '',
    classList: { contains: c => classes.has(c), add: c => classes.add(c), remove: c => classes.delete(c) },
    hasAttribute: k => Object.prototype.hasOwnProperty.call(map, k),
    getAttribute: k => (Object.prototype.hasOwnProperty.call(map, k) ? map[k] : null),
    querySelector: sel => {
      if (sel === '[data-provenance]') return kids.find(k => k.hasAttribute('data-provenance')) || null;
      return null;
    },
    querySelectorAll: sel => {
      if (sel === '[data-provenance]') return kids.filter(k => k.hasAttribute('data-provenance'));
      return [];
    },
  };
}

const tdFailedWordTrans = makeAttrNode({ 'data-col': 'word_translation' }, '[FAILED] timeout');
const tdPendingSelf = makeAttrNode({ 'data-col': 'word_translation', 'data-pending': 'true' }, '[FAILED] pending');
const tcNode = makeAttrNode({}, 'HTTP 429 Too Many Requests');
let queriedSelectors = [];

const sandbox = {
  console,
  window: {},
  navigator: { onLine: true },
  location: { protocol: 'http:', origin: 'http://127.0.0.1:18335', href: 'http://127.0.0.1:18335/session/20261218' },
  origin: 'http://127.0.0.1:18335',
  setTimeout: fakeSetTimeout,
  clearTimeout: fakeClearTimeout,
  setInterval: fakeSetInterval,
  clearInterval: fakeClearInterval,
  fetch: () => Promise.resolve({ ok: true }),
  addEventListener: (ev, fn) => {
    listeners[ev] = listeners[ev] || [];
    listeners[ev].push(fn);
  },
  escapeHtml: s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'),
  AppState: { isFinished: false, rows: {} },
  document: {
    hidden: false,
    body: makeAttrNode({ 'data-zid': '20261218060300' }, ''),
    addEventListener: () => {},
    getElementById: id => (id === 'translation-container' ? tcNode : null),
    querySelector: () => null,
    querySelectorAll: sel => {
      queriedSelectors.push(sel);
      if (sel.indexOf('word_translation') !== -1) return [tdFailedWordTrans, tdPendingSelf];
      return [];
    },
  },
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.createContext(sandbox);

for (const rel of [
  'web/js/translation-validation.js',
  'web/js/components/TranslationView.js',
  'web/js/services/sse.js',
]) {
  vm.runInContext(fs.readFileSync(root + '/' + rel, 'utf8'), sandbox, { filename: rel });
}

const tv = sandbox.TranslationValidation;
const sl = tv.SkeletonLifecycle;
const tps = sandbox.TranslationProviderSync;

// 1. cellHasProvenance rejects empty/whitespace provenance and accepts trimmed non-empty provenance
const emptyProvCell = makeAttrNode({ 'data-provenance': '' }, '...');
const wsProvCell = makeAttrNode({ 'data-provenance': '   ' }, '...');
const liveProvCell = makeAttrNode({ 'data-provenance': 'live:google' }, '...');
const mixedChildCell = makeAttrNode({}, '...', [
  makeAttrNode({ 'data-provenance': '' }, ''),
  makeAttrNode({ 'data-provenance': 'live:deepl' }, '...'),
]);

const provChecks = {
  emptyUnfinished: tv.isUnfinishedTranslationText(emptyProvCell, '...'),
  wsUnfinished: tv.isUnfinishedTranslationText(wsProvCell, '...'),
  liveUnfinished: tv.isUnfinishedTranslationText(liveProvCell, '...'),
  mixedChildUnfinished: tv.isUnfinishedTranslationText(mixedChildCell, '...'),
};

// 2. countDomTranslationFailures, isCardWordPending, inspectTranslationContainerPending & normalizeCardSkeletons
sandbox._kwWatchdogResolved = false;
const failedCards = [
  { seq_num: 1, sentence_idx: 1, translated_text: 'ok', words: [] },
  {
    seq_num: 2,
    sentence_idx: 2,
    translated_text: '[FAILED] text err',
    words: [
      { row_id: '20', token_order: 0, is_pending: false, translation: 'HTTP 429 Too Many Requests', ipa: '/a/' },
      { row_id: '21', token_order: 1, is_pending: false, translation: '[FAILED] timeout', morphology: 'NOUN' },
      { row_id: '22', token_order: 2, is_pending: false, translation: 'дом', ipa: '/d/' },
    ],
  },
];
const pendingBeforeResolve = sl.countPendingSkeletons(() => failedCards);
const selectorIncludedWordTrans = queriedSelectors.some(s => s.indexOf('td[data-col="word_translation"]') !== -1);
sandbox._kwWatchdogResolved = true;
const pendingAfterResolve = sl.countPendingSkeletons(() => failedCards);
sl.normalizeCardSkeletons('timeout', () => failedCards);
const normalizedWords = failedCards[1].words.map(w => ({
  id: w.row_id,
  trans: w.translation,
  ipa: w.ipa || '',
  morph: w.morphology || '',
}));
const normalizedCardText = failedCards[1].translated_text;

// 3. rewriteSkeletonMarkup preserves data-orig-title and syncs title + data-tooltip on word boundaries
const origWithTitle = '<span class="skeleton-loader" data-orig-title="x" title="Google...">Google...</span>';
const origWithoutTitle = '<span class="skeleton-loader" data-orig-title="x">Google...</span>';
const rewrittenWithTitle = tps.rewriteSkeletonMarkup(origWithTitle, 'Argos...', 'Argos');
const rewrittenWithoutTitle = tps.rewriteSkeletonMarkup(origWithoutTitle, 'Argos...', 'Argos');

// 4. sqlite-state.js hasLegacyStorageOrigin() returns false whenever window.origin === 'null' (data:, file:, about:)
function probeLegacyOrigin(protocol, originVal) {
  let touchedStorage = false;
  const stSandbox = {
    console,
    AbortController,
    performance: { getEntriesByType: () => [] },
    setTimeout: fakeSetTimeout,
    clearTimeout: fakeClearTimeout,
    location: { protocol, hash: '', href: protocol + '//opaque' },
    origin: originVal,
    history: { replaceState: () => {} },
    crypto: { getRandomValues: arr => { for (let i = 0; i < arr.length; i++) arr[i] = i + 1; return arr; } },
    localStorage: {
      getItem: () => { touchedStorage = true; return null; },
      removeItem: () => { touchedStorage = true; },
    },
    sessionStorage: {
      getItem: () => { touchedStorage = true; return null; },
      removeItem: () => { touchedStorage = true; },
    },
  };
  stSandbox.window = stSandbox;
  stSandbox.globalThis = stSandbox;
  vm.createContext(stSandbox);
  vm.runInContext(
    fs.readFileSync(root + '/web/js/features/sqlite-state.js', 'utf8'),
    stSandbox,
    { filename: 'web/js/features/sqlite-state.js' }
  );
  const client = stSandbox.SqliteState.create({
    zid: '20261218060300',
    connected: true,
    ui: { state_authority: 'sqlite', client_view_enabled: true },
    send: () => Promise.resolve({ active_card: 1, active_tokens: [], revision: 1, browser_imported: false }),
    restore: () => false,
    capture: () => ({ active_card: 1, active_tokens: [] }),
  });
  return client.start().then(() => touchedStorage);
}

// 5. DeskWatchdog: StaleStatusRead retries cleanupOrphanSkeletons on next heartbeat + stopPolling clears focus timer
let cleanupCalls = 0;
let stalePhase = true;
let stripCalls = 0;
let countCallsRun1 = 0;
let countCallsRun2 = 0;
let reconnectCalls = 0;
sandbox.SSEBridge.connect = () => {};
sandbox.SSEBridge.reconnect = () => { reconnectCalls += 1; };
sandbox.SSEBridge.subscribe = () => () => {};
sandbox.SSEBridge.isHttpOriginOrConfiguredBase = () => true;

function makeWatchdogDeps(countFn) {
  return {
    serverUrl: 'http://127.0.0.1:18335',
    fallbackZid: '20261218060300',
    isServerDisabled: () => false,
    readBootstrapTimeoutMs: () => 5000,
    countPendingSkeletons: countFn,
    stripSkeletonPlaceholderNode: () => { stripCalls += 1; },
    readSessionStatus: () => {
      cleanupCalls += 1;
      if (stalePhase) {
        stalePhase = false;
        const err = new Error('stale');
        err.name = 'StaleStatusRead';
        return Promise.reject(err);
      }
      return Promise.resolve({ ok: true, data: { stage: 'error', is_finished: false } });
    },
    isSavePending: () => false,
    isStreamRecoverySyncing: () => false,
    getLastManualStatusAt: () => null,
    backendHeaders: h => h || {},
    getApiToken: () => '',
    updateSyncFeedback: () => {},
  };
}

// Run 1 attaches listeners; Run 2 must refresh activeWatchdogCountPending binding
sandbox.DeskWatchdog.init(makeWatchdogDeps(() => { countCallsRun1 += 1; return 1; }));
sandbox.DeskWatchdog.init(makeWatchdogDeps(() => { countCallsRun2 += 1; return 1; }));
const count1BeforeEvents = countCallsRun1;
const count2BeforeEvents = countCallsRun2;

// Trigger focus -> schedules 150ms focusDebounceTimer -> stopPolling() cancels it before firing
(listeners.focus || []).forEach(fn => fn());
const focusTimersBeforeStop = Array.from(activeTimers.values()).filter(t => t.delay === 150).length;
sandbox.DeskWatchdog.stopPolling();
const focusTimersAfterStop = Array.from(activeTimers.values()).filter(t => t.delay === 150).length;
// Flush any remaining 150ms timers (should be none)
for (const [id, t] of Array.from(activeTimers.entries())) {
  if (t.delay === 150) { activeTimers.delete(id); t.fn(); }
}
const focusBindingUsedRun2 = (countCallsRun2 > count2BeforeEvents) && (countCallsRun1 === count1BeforeEvents);
const pollTimerAfterFocusStop = sandbox._kwSkeletonPollTimer;

// Trigger budget expiry (elapsed = 5000ms < hardCeiling 65000ms) -> call #1 aborts with StaleStatusRead
sandbox._kwAdvanceActiveElapsedMs(5000);
sandbox._kwPollSessionStatus();

Promise.resolve()
  .then(() => new Promise(r => process.nextTick(r)))
  .then(() => new Promise(r => process.nextTick(r)))
  .then(() => {
    const afterStale = {
      isHeartbeat: Boolean(sandbox._kwIsHeartbeat),
      resolved: Boolean(sandbox._kwWatchdogResolved),
      cleanupCalls,
    };
    // Next heartbeat poll at elapsed 8000ms (still < 65000ms) must retry cleanupOrphanSkeletons()
    sandbox._kwAdvanceActiveElapsedMs(3000);
    sandbox._kwPollSessionStatus();
    return new Promise(r => process.nextTick(r))
      .then(() => new Promise(r => process.nextTick(r)))
      .then(() => afterStale);
  })
  .then(async afterStale => {
    const dataNullTouched = await probeLegacyOrigin('data:', 'null');
    const fileNullTouched = await probeLegacyOrigin('file:', 'null');
    const httpValidTouched = await probeLegacyOrigin('http:', 'http://127.0.0.1:18335');
    const out = {
      provChecks,
      pendingBeforeResolve,
      pendingAfterResolve,
      selectorIncludedWordTrans,
      normalizedWords,
      normalizedCardText,
      rewrittenWithTitle,
      rewrittenWithoutTitle,
      storageOrigin: { dataNullTouched, fileNullTouched, httpValidTouched },
      focusDebounce: {
        focusTimersBeforeStop,
        focusTimersAfterStop,
        focusBindingUsedRun2,
        pollTimerAfterFocusStop,
        reconnectCalls,
      },
      staleCleanup: {
        afterStale,
        afterRetryResolved: Boolean(sandbox._kwWatchdogResolved),
        afterRetryCleanupCalls: cleanupCalls,
      },
    };
    process.stdout.write(JSON.stringify(out));
  })
  .catch(err => {
    process.stderr.write(String(err && err.stack || err));
    process.exit(1);
  });
"""
    proc = subprocess.run(
        ["node", "-e", node_script, str(repo_root)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)

    # 1. cellHasProvenance non-empty trimmed check
    assert data["provChecks"] == {
        "emptyUnfinished": True,
        "wsUnfinished": True,
        "liveUnfinished": False,
        "mixedChildUnfinished": False,
    }, data["provChecks"]

    # 2. Failure count + direct td pending exclusion + _kwWatchdogResolved suppression + normalization
    # Before resolve: 1 td failure (tdPendingSelf excluded) + 1 tc failure + 2 inactive words + 1 inactive text = 5
    assert data["selectorIncludedWordTrans"] is True
    assert data["pendingBeforeResolve"] == 5, data
    assert data["pendingAfterResolve"] == 0, data
    assert data["normalizedCardText"] == ""
    assert data["normalizedWords"] == [
        {"id": "20", "trans": "", "ipa": "/a/", "morph": ""},
        {"id": "21", "trans": "", "ipa": "", "morph": "NOUN"},
        {"id": "22", "trans": "дом", "ipa": "/d/", "morph": ""},
    ], data["normalizedWords"]

    # 3. Word-boundary title= & data-tooltip sync preserving data-orig-title="x"
    assert 'data-orig-title="x"' in data["rewrittenWithTitle"], data["rewrittenWithTitle"]
    assert 'title="Argos..."' in data["rewrittenWithTitle"], data["rewrittenWithTitle"]
    assert 'data-tooltip="Argos"' in data["rewrittenWithTitle"], data["rewrittenWithTitle"]
    assert 'data-orig-title="x"' in data["rewrittenWithoutTitle"], data["rewrittenWithoutTitle"]
    assert 'title="Argos..."' in data["rewrittenWithoutTitle"], data["rewrittenWithoutTitle"]
    assert 'data-tooltip="Argos"' in data["rewrittenWithoutTitle"], data["rewrittenWithoutTitle"]

    # 4. hasLegacyStorageOrigin() rejects window.origin === 'null' across data: and file:
    assert data["storageOrigin"] == {
        "dataNullTouched": False,
        "fileNullTouched": False,
        "httpValidTouched": True,
    }, data["storageOrigin"]

    # 5. focusDebounceTimer cancelled by stopPolling() + refreshed countPending binding
    assert data["focusDebounce"] == {
        "focusTimersBeforeStop": 1,
        "focusTimersAfterStop": 0,
        "focusBindingUsedRun2": True,
        "pollTimerAfterFocusStop": None,
        "reconnectCalls": 0,
    }, data["focusDebounce"]

    # 6. StaleStatusRead retries cleanupOrphanSkeletons() on next heartbeat poll (#1 stale, #2 retry, #3 post-timeout)
    assert data["staleCleanup"] == {
        "afterStale": {"isHeartbeat": True, "resolved": False, "cleanupCalls": 1},
        "afterRetryResolved": True,
        "afterRetryCleanupCalls": 3,
    }, data["staleCleanup"]


def test_step722_phase2_http_f1_f6_exact_owner_revisions_cache_sse_and_contradictory_batch(
    tmp_path: Path,
) -> None:
    """Step 7.22 Tasks 2.1-2.4: Real HTTP import + Save + SSE + cache/revision isolation for F1 & F6."""
    import sqlite3

    with _reword_world(tmp_path, backend="sqlite") as env:
        base_zid = "20261225224309"
        twin_zid = "20261225224309-1"
        missing_suffix = "20261225224309-9"
        text_zid = "lesson"
        project_zid = "project_7"

        def _import_tsv(zid: str, rows: list[list[str]]) -> None:
            tsv = "\n".join(["\t".join(HEADERS)] + ["\t".join(r) for r in rows]) + "\n"
            st, pay = _post_json(
                env.port,
                "/api/v1/sessions/import-tsv",
                {"tsv_content": tsv, "zid": zid, "slug": f"s-{zid}", "source_language": "de"},
            )
            assert st == 200, (zid, st, pay)

        _import_tsv(base_zid, [
            ["1", "Alpha", "alpha", "base-alpha", "1", "Alpha Beta.", "Base trans.", "", "", "0"],
            ["2", "Beta", "beta", "base-beta", "1", "Alpha Beta.", "Base trans.", "", "", "0"],
        ])
        _import_tsv(twin_zid, [
            ["1", "Alpha", "alpha", "twin-alpha", "1", "Alpha Beta.", "Twin trans.", "", "", "0"],
            ["2", "Beta", "beta", "twin-beta", "1", "Alpha Beta.", "Twin trans.", "", "", "0"],
        ])
        _import_tsv(text_zid, [
            ["1", "Gamma", "gamma", "lesson-gamma", "1", "Gamma.", "Lesson trans.", "", "", "0"],
        ])
        _import_tsv(project_zid, [
            ["1", "Delta", "delta", "proj-delta", "1", "Delta.", "Proj trans.", "", "", "0"],
        ])

        # Populate arbiter cache memos for both prefix twins to verify exact cache/revision/SSE isolation
        for zid_key in (base_zid, twin_zid):
            restored = env.adapter.restore_session(zid_key)
            with env.arbiter._lock:
                env.arbiter.sessions[zid_key] = {
                    "session_zid": zid_key,
                    "language": "de",
                    "headers": list(restored["headers"]),
                    "data_rows": [list(r) for r in restored["data_rows"]],
                    "fingerprint": desk.canonical_sqlite_fingerprint(restored),
                    "revision": 1,
                    "lock": threading.RLock(),
                }

        ch_base = events.EventDispatcher.get_instance().register(base_zid)
        ch_twin = events.EventDispatcher.get_instance().register(twin_zid)
        try:
            def _db_rows(zid: str) -> list[dict[str, Any]]:
                with sqlite3.connect(str(env.paths["sqlite_db_path"])) as conn:
                    conn.row_factory = sqlite3.Row
                    return [
                        dict(r)
                        for r in conn.execute(
                            "SELECT id, session_zid, sentence_index, token_order, lemma, word_destination, selected "
                            "FROM words WHERE session_zid = ? ORDER BY id ASC",
                            (zid,),
                        ).fetchall()
                    ]

            base_before = _db_rows(base_zid)
            base_fp_before = env.arbiter.sessions[base_zid]["fingerprint"]
            base_rev_before = env.arbiter._session_revisions.get(base_zid, 0)
            twin_fp_before = env.arbiter.sessions[twin_zid]["fingerprint"]
            twin_rev_before = env.arbiter._session_revisions.get(twin_zid, 0)

            # 1. Save selection & translation to suffixed twin 20261225224309-1
            st_twin, pay_twin = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": twin_zid,
                    "language": "de",
                    "deltas": [
                        {
                            "row_id": 0, "sentence_idx": 1, "token_order": 1,
                            "column": "WordDestination", "value": "TWIN-EDIT",
                        },
                        {"row_id": 0, "sentence_idx": 1, "token_order": 1, "column": "DeskSelected", "value": "1"},
                    ],
                },
            )
            assert st_twin == 200, pay_twin
            twin_data = pay_twin.get("data", pay_twin)
            assert twin_data["session_zid"] == twin_zid
            assert _db_rows(base_zid) == base_before
            twin_after = _db_rows(twin_zid)
            assert twin_after[0]["word_destination"] == "TWIN-EDIT" and twin_after[0]["selected"] == 1
            assert twin_after[1]["word_destination"] == "twin-beta" and twin_after[1]["selected"] == 0
            assert env.arbiter.sessions[base_zid]["fingerprint"] == base_fp_before
            assert env.arbiter._session_revisions.get(base_zid, 0) == base_rev_before
            assert env.arbiter.sessions[twin_zid]["fingerprint"] != twin_fp_before
            assert env.arbiter._session_revisions.get(twin_zid, 0) > twin_rev_before
            assert _drain(ch_base) == []
            twin_events = _drain(ch_twin)
            assert len(twin_events) == 1 and twin_events[0].get("session_zid") == twin_zid

            # 2. Missing suffix returns 404 without touching prefix or emitting SSE
            st_miss, _ = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": missing_suffix,
                    "language": "de",
                    "deltas": [{
                        "row_id": 0, "sentence_idx": 1, "token_order": 1,
                        "column": "WordDestination", "value": "NOPE",
                    }],
                },
            )
            assert st_miss == 404
            assert _db_rows(base_zid) == base_before
            assert _drain(ch_base) == [] and _drain(ch_twin) == []

            # 3. Textual owner & project-style owner save + receipt resolution succeed with exact keys
            now_ts = int(time.time())
            for owner_key, req_hex in ((text_zid, "1" * 32), (project_zid, "2" * 32)):
                st_ed, pay_ed = _post_json(
                    env.port,
                    "/session/save",
                    {
                        "session_zid": owner_key,
                        "language": "de",
                        "deltas": [{
                            "row_id": 0, "sentence_idx": 1, "token_order": 1,
                            "column": "WordDestination", "value": f"OK-{owner_key}",
                        }],
                    },
                )
                assert st_ed == 200 and pay_ed.get("data", pay_ed)["session_zid"] == owner_key
                assert _db_rows(owner_key)[0]["word_destination"] == f"OK-{owner_key}"

                del_body = {
                    "session_zid": owner_key,
                    "language": "de",
                    "save_request_id": f"{now_ts:010d}-{req_hex}",
                    "deltas": [{"row_id": 0, "sentence_idx": 1, "token_order": 1, "column": "_delete", "value": True}],
                }
                st_del, pay_del = _post_json(env.port, "/session/save", del_body)
                assert st_del == 200 and pay_del.get("data", pay_del)["session_zid"] == owner_key
                st_rec, pay_rec = _post_json(env.port, "/session/save-receipt", del_body)
                rec_data = pay_rec.get("data", pay_rec)
                assert (
                    st_rec == 200
                    and rec_data["status"] == "committed"
                    and rec_data["result"]["session_zid"] == owner_key
                )

            # 4. Contradictory Alpha/Beta batch over HTTP rejects cleanly with zero DB, revision, or SSE effects
            twin_pre_bad = _db_rows(twin_zid)
            twin_rev_pre_bad = env.arbiter._session_revisions.get(twin_zid, 0)
            beta_twin_id = twin_pre_bad[1]["id"]
            st_bad, _ = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": twin_zid,
                    "language": "de",
                    "deltas": [
                        {
                            "row_id": 0, "sentence_idx": 1, "token_order": 1,
                            "column": "WordDestination", "value": "ROLLBACK-ME",
                        },
                        {
                            "row_id": 0, "sentence_idx": 1, "token_order": 1, "target_lemma": "alpha",
                            "word_id": beta_twin_id, "column": "_delete", "value": True,
                        },
                    ],
                },
            )
            assert st_bad in (400, 422)
            assert _db_rows(twin_zid) == twin_pre_bad
            assert env.arbiter._session_revisions.get(twin_zid, 0) == twin_rev_pre_bad
            assert _drain(ch_twin) == []
            assert _drain(ch_base) == []
        finally:
            events.EventDispatcher.get_instance().unregister(base_zid, ch_base)
            events.EventDispatcher.get_instance().unregister(twin_zid, ch_twin)


def _capture_phase3_call(sink: list[Any], fn: Any, *args: Any, **kwargs: Any) -> None:
    try:
        sink.append(fn(*args, **kwargs))
    except Exception as exc:
        sink.append(exc)


def _make_phase3_tsv_race_env(tmp_path: Path):
    cfg, paths, _, _ = desk.load_config()
    results_dir = tmp_path / "results"
    fav_dir = tmp_path / "favorites"
    results_dir.mkdir(parents=True, exist_ok=True)
    fav_dir.mkdir(parents=True, exist_ok=True)
    cfg.set("storage", "backend", "tsv")
    cfg.set("settings", "results_dir", str(results_dir))
    cfg.set("settings", "favorites_dir", str(fav_dir))
    cfg.set("settings", "favorites_prefix", "")
    cfg.set("settings", "send_to_anki_after_export", "false")
    cfg.set("settings", "save_to_favorites_on_export", "true")
    paths = dict(paths, storage_backend="tsv", results_dir=results_dir, favorites_dir=fav_dir)
    headers = [
        "TokenOrder", "SentenceSourceIndex", "SentenceSource",
        "Quotation", "WordSource", "WordDestination", "DeskSelected",
    ]
    init_rows = [
        ["0", "1", "Alpha Beta.", "Alpha", "alpha", "Alpha", "0"],
        ["1", "1", "Alpha Beta.", "Beta", "beta", "Beta", "0"],
    ]
    return cfg, paths, results_dir, headers, init_rows


def test_step722_phase3_f3_tsv_export_save_canonical_lock_and_commit_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 7.22 Tasks 3.1, 3.3: Export and Save share one canonical TSV lock across commit orders & aliases."""
    from kardenwort_desk import (
        ErrorCode,
        StructuredError,
        compute_content_fingerprint,
        core_edit_save,
        core_export,
        load_tsv_rows,
        save_tsv_rows_safely,
    )

    cfg, paths, results_dir, headers, init_rows = _make_phase3_tsv_race_env(tmp_path)
    zid = "20261225230301"
    tsv_path = results_dir / f"{zid}-race.en.tsv"
    save_tsv_rows_safely(tsv_path, [], headers, init_rows)
    fp_initial = compute_content_fingerprint(init_rows)

    # 1. Commit order A: Concurrent Save commits USER-EDIT on Beta while Export is preparing.
    entered_prep = threading.Event()
    release_prep = threading.Event()
    orig_exec_export = desk.execute_export

    def _paused_exec_export(*args, **kwargs):
        if not entered_prep.is_set():
            entered_prep.set()
            assert release_prep.wait(timeout=10), "Barrier never released"
        return orig_exec_export(*args, **kwargs)

    export_outcome: list[Any] = []
    with monkeypatch.context() as mp:
        mp.setattr(desk, "execute_export", _paused_exec_export)
        t_exp = threading.Thread(
            target=lambda: _capture_phase3_call(
                export_outcome, core_export, tsv_path, [0], cfg, paths,
                fingerprint=fp_initial, zid=zid, language="en",
            )
        )
        t_exp.start()
        assert entered_prep.wait(timeout=10)
        alias_path = results_dir / ".." / "results" / tsv_path.name.upper()
        save_res = core_edit_save(
            alias_path,
            [{"row_id": 1, "sentence_idx": 1, "token_order": 1, "column": "WordDestination", "value": "USER-EDIT"}],
            cfg, paths, fingerprint=fp_initial, zid=zid, language="en",
        )
        assert save_res["status"] == "success"
        release_prep.set()
        t_exp.join(timeout=10)

    assert len(export_outcome) == 1
    assert isinstance(export_outcome[0], StructuredError) and export_outcome[0].error_code == ErrorCode.ROW_STALE
    _, _, rows_after_a = load_tsv_rows(tsv_path)
    assert rows_after_a[1][5] == "USER-EDIT" and rows_after_a[0][6] == "0"

    # Compatible minimal merge without stale fingerprint preserves USER-EDIT on Beta while marking ONLY Alpha selected
    exp_ok = core_export(
        tsv_path, None, cfg, paths, zid=zid, language="en",
        target_coordinates=[{"sentence_idx": 1, "token_order": 0, "target_lemma": "alpha"}],
    )
    assert exp_ok.get("exported_count") == 1
    _, _, rows_after_b = load_tsv_rows(tsv_path)
    assert rows_after_b[0][6] == "1" and rows_after_b[1][5] == "USER-EDIT"

    # 2. Commit order B: Export acquires canonical lock FIRST; Save via alias blocks until Export commits.
    zid3 = "20261225230303"
    tsv_path3 = results_dir / f"{zid3}-orderb.en.tsv"
    save_tsv_rows_safely(tsv_path3, [], headers, init_rows)
    fp_orderb = compute_content_fingerprint(init_rows)

    exp_locked = threading.Event()
    release_exp_lock = threading.Event()
    orig_save_safely = desk.save_tsv_rows_safely

    def _pause_during_study_write(*args, **kwargs):
        if kwargs.get("purpose") == "study" and not exp_locked.is_set():
            exp_locked.set()
            assert release_exp_lock.wait(timeout=10), "Order-B barrier never released"
        return orig_save_safely(*args, **kwargs)

    orderb_exp_out: list[Any] = []
    orderb_save_out: list[Any] = []
    alias_path3 = results_dir / ".." / "results" / tsv_path3.name.upper()
    with monkeypatch.context() as mp:
        mp.setattr(desk, "save_tsv_rows_safely", _pause_during_study_write)
        t_b_exp = threading.Thread(
            target=lambda: _capture_phase3_call(
                orderb_exp_out, core_export, tsv_path3, [0], cfg, paths, zid=zid3, language="en"
            )
        )
        t_b_exp.start()
        assert exp_locked.wait(timeout=10)
        t_b_save = threading.Thread(
            target=lambda: _capture_phase3_call(
                orderb_save_out, core_edit_save, alias_path3,
                [{
                    "row_id": 1, "sentence_idx": 1, "token_order": 1,
                    "column": "WordDestination", "value": "ORDER-B-STALE",
                }],
                cfg, paths, fingerprint=fp_orderb, zid=zid3, language="en",
            )
        )
        t_b_save.start()
        release_exp_lock.set()
        t_b_exp.join(timeout=10)
        t_b_save.join(timeout=10)

    assert len(orderb_exp_out) == 1 and orderb_exp_out[0].get("exported_count") == 1
    assert len(orderb_save_out) == 1 and isinstance(orderb_save_out[0], StructuredError)
    assert orderb_save_out[0].error_code == ErrorCode.ROW_STALE
    _, _, rows_b1 = load_tsv_rows(tsv_path3)
    assert rows_b1[0][6] == "1" and rows_b1[1][5] == "Beta"

    core_edit_save(
        alias_path3,
        [{"row_id": 1, "sentence_idx": 1, "token_order": 1, "column": "WordDestination", "value": "ORDER-B-FRESH"}],
        cfg, paths, fingerprint=compute_content_fingerprint(rows_b1), zid=zid3, language="en",
    )
    _, _, rows_b2 = load_tsv_rows(tsv_path3)
    assert rows_b2[0][6] == "1" and rows_b2[1][5] == "ORDER-B-FRESH"


def test_step722_phase3_f3_tsv_export_replace_failure_and_importer_lock_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 7.22 Task 3.3: Failed TSV replace reports artifact without dispatch; locks release before importer."""
    from kardenwort_desk import StructuredError, core_export, load_tsv_rows, save_tsv_rows_safely

    cfg, paths, results_dir, headers, init_rows = _make_phase3_tsv_race_env(tmp_path)
    cfg.set("settings", "send_to_anki_after_export", "true")
    zid2 = "20261225230302"
    tsv_path2 = results_dir / f"{zid2}-failrep.en.tsv"
    save_tsv_rows_safely(tsv_path2, [], headers, init_rows)

    importer_calls: list[Any] = []
    lock_held_during_importer: list[bool] = []

    def _probe_importer(*a, **kw):
        with desk.file_lock(tsv_path2):
            lock_held_during_importer.append(False)
        importer_calls.append((a, kw))
        return (1234, "log")

    orig_replace = os.replace

    def _fail_working_replace(src, dst):
        if os.path.normcase(os.path.realpath(str(dst))) == os.path.normcase(os.path.realpath(str(tsv_path2))):
            raise PermissionError("Simulated working TSV replace lock failure")
        return orig_replace(src, dst)

    monkeypatch.setattr(desk, "dispatch_export_import", _probe_importer)
    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", _fail_working_replace)
        with pytest.raises(StructuredError) as rep_err:
            core_export(tsv_path2, [0], cfg, paths, zid=zid2, language="en")

    assert importer_calls == [], "Importer MUST NOT dispatch when source selection patch fails"
    assert rep_err.value.details and rep_err.value.details.get("published_artifact")
    assert Path(rep_err.value.details["published_artifact"]).is_file()
    _, _, rows_preserved = load_tsv_rows(tsv_path2)
    assert rows_preserved == init_rows

    # Clean export dispatches importer strictly AFTER releasing canonical source lock
    exp_imp = core_export(tsv_path2, [0], cfg, paths, zid=zid2, language="en")
    assert exp_imp.get("import_started") is True
    assert len(importer_calls) == 1 and lock_held_during_importer == [False]


def test_step723_phase2_a2_http_conflicting_sentences_receipts_events_and_export_overview(
    tmp_path: Path,
) -> None:
    """Step 7.23 Phase 2 (A2/D1): HTTP Save/receipt/tag/export strict selectors, zero events/receipts on reject."""
    import sqlite3

    with _reword_world(tmp_path, backend="sqlite") as env:
        ord_zid = "20261226024227"
        suf_zid = "20261226024227-1"
        now_ts = int(time.time())

        def _seed_cat_dog(owner: str) -> None:
            tsv = "\n".join([
                "\t".join(HEADERS),
                "\t".join(["0", "Cat", "Cat", "cat-orig", "1", "Cat.", "Kot.", "", "", "0"]),
                "\t".join(["0", "Dog", "Dog", "dog-orig", "2", "Dog.", "Pes.", "", "", "0"]),
            ]) + "\n"
            st, pay = _post_json(
                env.port,
                "/api/v1/sessions/import-tsv",
                {"tsv_content": tsv, "zid": owner, "slug": f"s-{owner}", "source_language": "en"},
            )
            assert st == 200, (owner, st, pay)

        def _cold_state(owner: str) -> tuple[list[dict[str, Any]], list[tuple[int, int, int]], int]:
            with sqlite3.connect(str(env.paths["sqlite_db_path"])) as conn:
                conn.row_factory = sqlite3.Row
                words = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT id, session_zid, sentence_index, token_order, lemma, word_destination, selected "
                        "FROM words WHERE session_zid = ? ORDER BY id ASC",
                        (owner,),
                    ).fetchall()
                ]
                ov = [
                    (int(r[0]), int(r[1]), int(r[2]))
                    for r in conn.execute(
                        "SELECT sentence_index, token_order, selected FROM overview_selections "
                        "WHERE session_zid = ? ORDER BY sentence_index ASC, token_order ASC",
                        (owner,),
                    ).fetchall()
                ]
                rcpts = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM save_receipts WHERE session_zid = ?", (owner,)
                    ).fetchone()[0]
                )
                return words, ov, rcpts

        _seed_cat_dog(ord_zid)
        _seed_cat_dog(suf_zid)

        ch_ord = events.EventDispatcher.get_instance().register(ord_zid)
        ch_suf = events.EventDispatcher.get_instance().register(suf_zid)
        try:
            for owner_idx, (owner, ch) in enumerate(((ord_zid, ch_ord), (suf_zid, ch_suf))):
                before_words, before_ov, before_rcpts = _cold_state(owner)
                rev_before = env.arbiter._session_revisions.get(owner, 0)
                cat_id = [w["id"] for w in before_words if w["lemma"] == "Cat"][0]
                dog_id = [w["id"] for w in before_words if w["lemma"] == "Dog"][0]
                sel_cat = {"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "DeskSelected", "value": "1"}

                bad_deltas = [
                    {"row_id": 0, "sentence_idx": 1, "target_sentence_idx": 2, "token_order": 0,
                     "overview": True, "column": "_delete", "value": True},
                    {"row_id": 0, "sentence_idx": 1, "target_sentence_idx": 2, "token_order": 0,
                     "overview": False, "column": "_delete", "value": True},
                    {"row_id": 0, "sentence_idx": 1, "target_sentence_idx": 2, "token_order": 0,
                     "overview": "false", "column": "_delete", "value": True},
                    {"row_id": 0, "sentence_idx": 1, "target_sentence_idx": 2, "token_order": 0,
                     "overview": False, "word_id": cat_id, "column": "_delete", "value": True},
                    {"row_id": 0, "sentence_idx": 1, "target_sentence_idx": 2, "token_order": 0,
                     "overview": True, "word_id": dog_id, "column": "_delete", "value": True},
                    {"row_id": 0, "sentence_idx": 1, "target_sentence_idx": 2, "token_order": 0,
                     "overview": False, "column": "DeskSelected", "value": "1"},
                    {"row_id": 0, "sentence_idx": 1, "target_sentence_idx": 2, "token_order": 0,
                     "column": "WordDestination", "value": "corrupt"},
                ]
                for idx, bad_d in enumerate(bad_deltas):
                    payload: dict[str, Any] = {
                        "session_zid": owner, "language": "en", "deltas": [sel_cat, bad_d],
                    }
                    st, res = _post_json(env.port, "/session/save", payload)
                    assert st == 400 and res.get("error_code") == "INVALID_PAYLOAD", (owner, idx, st, res)
                    assert _cold_state(owner) == (before_words, before_ov, before_rcpts)
                    assert env.arbiter._session_revisions.get(owner, 0) == rev_before
                    assert _drain(ch) == []

                    if bad_d["column"] == "_delete":
                        req_id = f"{now_ts:010d}-{(owner_idx + 1):01d}{idx:031x}"
                        st_r, res_r = _post_json(
                            env.port, "/session/save", dict(payload, save_request_id=req_id)
                        )
                        assert st_r == 400 and res_r.get("error_code") == "INVALID_PAYLOAD", (owner, idx, st_r, res_r)
                        assert _cold_state(owner) == (before_words, before_ov, before_rcpts)
                        assert env.arbiter._session_revisions.get(owner, 0) == rev_before
                        assert _drain(ch) == []

                # Missing non-ID delete -> 404 NOT_FOUND, zero events/revisions
                st_miss, res_miss = _post_json(
                    env.port, "/session/save",
                    {
                        "session_zid": owner, "language": "en",
                        "deltas": [{"row_id": 0, "sentence_idx": 1, "token_order": 9,
                                    "column": "_delete", "value": True}],
                    },
                )
                assert st_miss == 404 and res_miss.get("error_code") == "NOT_FOUND", (st_miss, res_miss)
                assert _cold_state(owner) == (before_words, before_ov, before_rcpts)
                assert _drain(ch) == []

            # Export routes reject non-boolean string "overview": "false" with 400 INVALID_PAYLOAD
            st_exp1, pay_exp1 = _post_json(
                env.port, "/session/export", {"session_zid": ord_zid, "language": "en", "overview": "false"}
            )
            assert st_exp1 == 400 and pay_exp1.get("error_code") == "INVALID_PAYLOAD", (st_exp1, pay_exp1)
            st_exp2, pay_exp2 = _post_json(
                env.port, "/api/v1/export",
                {"session_zid": ord_zid, "language": "en", "selected_row_ids": [0], "overview": "false"},
            )
            assert st_exp2 == 400 and pay_exp2.get("error_code") == "INVALID_PAYLOAD", (st_exp2, pay_exp2)

            # Non-editable column retains 500 DESK_FAILED; deltas=[] succeeds on active session
            st_500, pay_500 = _post_json(
                env.port, "/session/save",
                {
                    "session_zid": ord_zid, "language": "en",
                    "deltas": [{"row_id": 0, "sentence_idx": 1, "token_order": 0,
                                "column": "SentenceSource", "value": "bad"}],
                },
            )
            assert st_500 == 500 and pay_500.get("error_code") == "DESK_FAILED", (st_500, pay_500)
            st_empty, pay_empty = _post_json(
                env.port, "/session/save", {"session_zid": ord_zid, "language": "en", "deltas": []}
            )
            assert st_empty == 200, (st_empty, pay_empty)
            _drain(ch_ord)

            # Completed receipt retry after original word is gone: same result, zero second SSE event;
            # reused request_id with changed payload or owner -> 409 ROW_STALE; fenced uncommitted -> uncommitted
            req_done = f"{now_ts:010d}-{'9' * 32}"
            del_body = {
                "session_zid": ord_zid, "language": "en", "save_request_id": req_done,
                "deltas": [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "_delete", "value": True}],
            }
            st_d1, pay_d1 = _post_json(env.port, "/session/save", del_body)
            assert st_d1 == 200, (st_d1, pay_d1)
            assert len(_drain(ch_ord)) == 1
            st_d2, pay_d2 = _post_json(env.port, "/session/save", del_body)
            assert st_d2 == 200 and pay_d2.get("data", pay_d2) == pay_d1.get("data", pay_d1)
            assert _drain(ch_ord) == []

            st_stale_pay, pay_sp = _post_json(
                env.port, "/session/save",
                dict(del_body, deltas=[{"row_id": 0, "sentence_idx": 2, "token_order": 0,
                                        "column": "_delete", "value": True}]),
            )
            assert st_stale_pay == 409 and pay_sp.get("error_code") == "ROW_STALE", (st_stale_pay, pay_sp)
            st_stale_own, pay_so = _post_json(
                env.port, "/session/save", dict(del_body, session_zid=suf_zid)
            )
            assert st_stale_own == 409 and pay_so.get("error_code") == "ROW_STALE", (st_stale_own, pay_so)

            req_fence = f"{now_ts:010d}-{'8' * 32}"
            fence_body = {
                "session_zid": suf_zid, "language": "en", "save_request_id": req_fence,
                "deltas": [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "_delete", "value": True}],
            }
            st_f1, pay_f1 = _post_json(env.port, "/session/save-receipt", fence_body)
            assert st_f1 == 200 and pay_f1.get("data", pay_f1)["status"] == "uncommitted"
            suf_before_fence = _cold_state(suf_zid)[0]
            st_f2, pay_f2 = _post_json(env.port, "/session/save", fence_body)
            assert st_f2 == 200 and pay_f2.get("data", pay_f2) == {"status": "uncommitted"}
            assert _cold_state(suf_zid)[0] == suf_before_fence
            assert _drain(ch_suf) == []
        finally:
            events.EventDispatcher.get_instance().unregister(ord_zid, ch_ord)
            events.EventDispatcher.get_instance().unregister(suf_zid, ch_suf)


def _step724_http_seed_session(env: Any, owner: str, rows: list[list[str]], *, language: str = "de") -> None:
    tsv = "\n".join(["\t".join(HEADERS), *("\t".join(r) for r in rows)]) + "\n"
    st, pay = _post_json(
        env.port,
        "/api/v1/sessions/import-tsv",
        {"tsv_content": tsv, "zid": owner, "slug": f"s-{owner}", "source_language": language},
    )
    assert st == 200, (owner, st, pay)


def _step724_http_cold_state(
    db_path: Path, owner: str
) -> tuple[list[dict[str, Any]], list[Any], list[dict[str, Any]]]:
    import sqlite3
    import kardenwort_overview_membership as overview_membership

    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        words = [
            dict(r)
            for r in conn.execute(
                "SELECT id, session_zid, sentence_index, token_order, quotation, lemma, "
                "word_destination, selected FROM words WHERE session_zid = ? ORDER BY id ASC",
                (owner,),
            ).fetchall()
        ]
        ov = overview_membership.read_session_overview_entries(conn, owner)
        rcpts = [
            dict(r)
            for r in conn.execute(
                "SELECT request_id, session_zid, digest, expires_at, outcome "
                "FROM save_receipts WHERE session_zid = ? ORDER BY request_id ASC",
                (owner,),
            ).fetchall()
        ]
        return words, ov, rcpts


def test_step724_phase2_r2_http_receipt_positive_control_and_legacy_echo(tmp_path: Path) -> None:
    """Step 7.24 Phase 2 (R2b/R2c positive control): Ordinary receipt recovery, fence, & legacy-echo compatibility."""
    import sqlite3

    with _reword_world(tmp_path, backend="sqlite") as env:
        db_path = Path(env.paths["sqlite_db_path"])
        ord_zid = "20261227112001"
        legacy_zid = "20261227112002"
        other_zid = "20261227112003"
        now_ts = int(time.time())

        haus_baum_rows = [
            ["0", "Haus", "Haus", "dom", "1", "Haus.", "Dom.", "", "", "1"],
            ["0", "Baum", "Baum", "derevo", "2", "Baum.", "Derevo.", "", "", "0"],
        ]
        _step724_http_seed_session(env, ord_zid, haus_baum_rows)
        _step724_http_seed_session(env, legacy_zid, haus_baum_rows)
        _step724_http_seed_session(env, other_zid, haus_baum_rows)

        assert env.adapter.update_word_selection(
            ord_zid, 0, 0, True, target_sentence_idx=1, overview=True
        ) is True
        assert env.adapter.update_word_selection(
            legacy_zid, 0, 0, True, target_sentence_idx=1, overview=True
        ) is True

        ch_ord = events.EventDispatcher.get_instance().register(ord_zid)
        ch_leg = events.EventDispatcher.get_instance().register(legacy_zid)
        try:
            # 1. Ordinary identified Delete (no rename) -> receipt lookup, duplicate, Undo by receipt
            words_before, ov_before, _ = _step724_http_cold_state(db_path, ord_zid)
            assert ov_before == [(1, 0)]
            haus_row = [w for w in words_before if w["lemma"] == "Haus"][0]
            baum_row = [w for w in words_before if w["lemma"] == "Baum"][0]

            req_del = f"{now_ts:010d}-{'a' * 32}"
            del_body = {
                "session_zid": ord_zid, "language": "de", "save_request_id": req_del,
                "deltas": [{
                    "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                    "column": "_delete", "value": True,
                }],
            }
            st_d1, pay_d1 = _post_json(env.port, "/session/save", del_body)
            assert st_d1 == 200, (st_d1, pay_d1)
            res_d1 = pay_d1.get("data", pay_d1)
            evs_d1 = _drain(ch_ord)
            assert len(evs_d1) == 1
            assert evs_d1[0]["deltas"][0]["target_lemma"] == "Haus"
            assert res_d1["deleted_rows"][0]["target_lemma"] == "Haus"
            assert "row_id" not in res_d1["deleted_rows"][0]

            # Committed lookup & duplicate yield identical outcome with zero extra SSE events
            st_lk, pay_lk = _post_json(env.port, "/session/save-receipt", del_body)
            assert st_lk == 200 and pay_lk.get("data", pay_lk) == {"status": "committed", "result": res_d1}
            assert _drain(ch_ord) == []
            st_dup, pay_dup = _post_json(env.port, "/session/save", del_body)
            assert st_dup == 200 and pay_dup.get("data", pay_dup) == res_d1
            assert _drain(ch_ord) == []

            # Reused request_id with altered payload or foreign session fails with 409 ROW_STALE
            st_bad_dig, pay_bad_dig = _post_json(
                env.port, "/session/save",
                dict(del_body, deltas=[{
                    "row_id": 1, "sentence_idx": 2, "token_order": 0, "target_lemma": "Baum",
                    "column": "_delete", "value": True,
                }]),
            )
            assert st_bad_dig == 409 and pay_bad_dig.get("error_code") == "ROW_STALE"
            st_bad_own, pay_bad_own = _post_json(
                env.port, "/session/save", dict(del_body, session_zid=other_zid)
            )
            assert st_bad_own == 409 and pay_bad_own.get("error_code") == "ROW_STALE"
            assert _drain(ch_ord) == []

            # Undo via restore_receipt restores exact row, ID, and Overview membership
            req_undo = f"{now_ts:010d}-{'b' * 32}"
            undo_body = {
                "session_zid": ord_zid, "language": "de", "save_request_id": req_undo,
                "fingerprint": res_d1["fingerprint"],
                "deltas": [{
                    "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                    "column": "_delete", "value": False, "restore_receipt": req_del,
                }],
            }
            st_u, pay_u = _post_json(env.port, "/session/save", undo_body)
            assert st_u == 200, (st_u, pay_u)
            assert len(_drain(ch_ord)) == 1
            words_after, ov_after, _ = _step724_http_cold_state(db_path, ord_zid)
            assert words_after == [haus_row, baum_row]
            assert ov_after == [(1, 0)]

            # 2. Fenced uncommitted receipt cannot authorize restore_receipt
            req_fence = f"{now_ts:010d}-{'c' * 32}"
            fence_body = {
                "session_zid": other_zid, "language": "de", "save_request_id": req_fence,
                "deltas": [{
                    "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                    "column": "_delete", "value": True,
                }],
            }
            st_f, pay_f = _post_json(env.port, "/session/save-receipt", fence_body)
            assert st_f == 200 and pay_f.get("data", pay_f) == {"status": "uncommitted"}
            st_fu, pay_fu = _post_json(
                env.port, "/session/save",
                {
                    "session_zid": other_zid, "language": "de",
                    "save_request_id": f"{now_ts:010d}-{'d' * 32}",
                    "deltas": [{
                        "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                        "column": "_delete", "value": False, "restore_receipt": req_fence,
                    }],
                },
            )
            assert st_fu == 409 and pay_fu.get("error_code") == "ROW_STALE"

            # 3. Legacy-echo committed receipt (echoes target_lemma='Haus', record has lemma='Heim'):
            #    stored outcome stays immutable; restore with 'Haus' fails, restore with 'Heim' succeeds.
            leg_words_0, _, _ = _step724_http_cold_state(db_path, legacy_zid)
            leg_haus = [w for w in leg_words_0 if w["lemma"] == "Haus"][0]
            leg_baum = [w for w in leg_words_0 if w["lemma"] == "Baum"][0]
            with sqlite3.connect(str(db_path)) as conn:
                conn.row_factory = sqlite3.Row
                full_rec = dict(
                    conn.execute("SELECT * FROM words WHERE id = ?", (leg_haus["id"],)).fetchone()
                )
            full_rec["lemma"] = "Heim"
            full_rec["_overview_selected"] = True
            with sqlite3.connect(str(db_path)) as conn:
                conn.execute("DELETE FROM words WHERE id = ?", (leg_haus["id"],))
                conn.execute("DELETE FROM overview_selections WHERE session_zid = ?", (legacy_zid,))
                conn.commit()

            leg_req_id = f"{now_ts:010d}-{'e' * 32}"
            leg_orig_deltas = [
                {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                 "column": "WordSource", "value": "Heim"},
                {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                 "column": "_delete", "value": True},
            ]
            leg_rcpt = SaveReceipt.from_snapshot(leg_req_id, legacy_zid, leg_orig_deltas, None, "de")
            leg_outcome = {
                "status": "success",
                "deleted_rows": [{
                    "column": "_delete", "sentence_idx": 1, "token_order": 0, "value": True,
                    "target_lemma": "Haus", "restore": [full_rec],
                }],
                "fingerprint": "legacy-fp",
                "session_zid": legacy_zid,
                "zid": "20261227112009",
            }
            with sqlite3.connect(str(db_path)) as conn:
                conn.execute(
                    "INSERT INTO save_receipt_clock VALUES (1, ?) "
                    "ON CONFLICT(singleton) DO UPDATE SET last_seen = max(last_seen, excluded.last_seen)",
                    (now_ts,),
                )
                leg_rcpt.store(conn, leg_outcome)
                conn.commit()
            raw_leg_before = _step724_http_cold_state(db_path, legacy_zid)[2][0]["outcome"]

            # Recovery echoes historical stored outcome verbatim
            st_rl, pay_rl = _post_json(
                env.port, "/session/save-receipt",
                {"session_zid": legacy_zid, "language": "de", "save_request_id": leg_req_id,
                 "deltas": leg_orig_deltas},
            )
            assert st_rl == 200 and pay_rl.get("data", pay_rl) == {"status": "committed", "result": leg_outcome}
            assert _drain(ch_leg) == []

            # Substituting old selector 'Haus' is rejected even against legacy-echo receipt
            st_lh, pay_lh = _post_json(
                env.port, "/session/save",
                {
                    "session_zid": legacy_zid, "language": "de",
                    "save_request_id": f"{now_ts:010d}-{'f' * 32}",
                    "deltas": [{
                        "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                        "column": "_delete", "value": False, "restore_receipt": leg_req_id,
                    }],
                },
            )
            assert st_lh == 409 and pay_lh.get("error_code") == "ROW_STALE"
            assert _drain(ch_leg) == []

            # Restoring with actual deletion-time lemma 'Heim' succeeds without rewriting stored receipt
            st_lm, pay_lm = _post_json(
                env.port, "/session/save",
                {
                    "session_zid": legacy_zid, "language": "de",
                    "save_request_id": f"{now_ts:010d}-{'0' * 31}1",
                    "deltas": [{
                        "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Heim",
                        "column": "_delete", "value": False, "restore_receipt": leg_req_id,
                    }],
                },
            )
            assert st_lm == 200, (st_lm, pay_lm)
            assert len(_drain(ch_leg)) == 1
            leg_words_after, leg_ov_after, leg_rcpts_after = _step724_http_cold_state(db_path, legacy_zid)
            assert leg_words_after == [dict(leg_haus, lemma="Heim"), leg_baum]
            assert leg_ov_after == [(1, 0)]
            assert [r["outcome"] for r in leg_rcpts_after if r["request_id"] == leg_req_id] == [raw_leg_before]
        finally:
            events.EventDispatcher.get_instance().unregister(ord_zid, ch_ord)
            events.EventDispatcher.get_instance().unregister(legacy_zid, ch_leg)


def test_step724_phase2_r2_http_renamed_deletion_receipts_and_controls(tmp_path: Path) -> None:
    """Step 7.24 Phase 2 (R2a, R2b, R2e, R2g): HTTP Save/receipt/SSE parity for renamed deletions."""
    import copy
    import sqlite3

    with _reword_world(tmp_path, backend="sqlite") as env:
        db_path = Path(env.paths["sqlite_db_path"])
        ord_zid = "20261227112101"
        rcpt_zid = "20261227112102"
        other_zid = "20261227112103"
        beim_zid = "20261227112104"
        now_ts = int(time.time())

        haus_baum_rows = [
            ["0", "Haus", "Haus", "dom", "1", "Haus.", "Dom.", "", "", "1"],
            ["0", "Baum", "Baum", "derevo", "2", "Baum.", "Derevo.", "", "", "0"],
        ]
        for owner in (ord_zid, rcpt_zid, other_zid):
            _step724_http_seed_session(env, owner, haus_baum_rows)
            assert env.adapter.update_word_selection(
                owner, 0, 0, True, target_sentence_idx=1, overview=True
            ) is True

        _step724_http_seed_session(
            env,
            beim_zid,
            [
                ["0", "Beim", "bei", "pri", "1", "Beim.", "Pri.", "", "", "1"],
                ["0", "Beim", "der", "art", "1", "Beim.", "Pri.", "", "", "0"],
                ["0", "Baum", "Baum", "derevo", "2", "Baum.", "Derevo.", "", "", "0"],
            ],
        )
        assert env.adapter.update_word_selection(
            beim_zid, 0, 0, True, target_sentence_idx=1, target_lemma="bei", overview=True
        ) is True

        ch_ord = events.EventDispatcher.get_instance().register(ord_zid)
        ch_rcpt = events.EventDispatcher.get_instance().register(rcpt_zid)
        ch_beim = events.EventDispatcher.get_instance().register(beim_zid)
        try:
            # 1. Ordinary HTTP /session/save (no save_request_id) -- R2a
            ord_before, _, _ = _step724_http_cold_state(db_path, ord_zid)
            ord_haus = [w for w in ord_before if w["lemma"] == "Haus"][0]
            ord_baum = [w for w in ord_before if w["lemma"] == "Baum"][0]
            ord_deltas = [
                {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                 "column": "WordSource", "value": "Heim"},
                {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                 "column": "WordDestination", "value": "zhilishche"},
                {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                 "column": "_delete", "value": True},
            ]
            st_o1, pay_o1 = _post_json(
                env.port, "/session/save", {"session_zid": ord_zid, "language": "de", "deltas": ord_deltas}
            )
            assert st_o1 == 200, (st_o1, pay_o1)
            res_o1 = pay_o1.get("data", pay_o1)
            evs_o1 = _drain(ch_ord)
            assert len(evs_o1) == 1
            assert [d["target_lemma"] for d in evs_o1[0]["deltas"]] == ["Haus", "Haus", "Haus"]
            del_o1 = res_o1["deleted_rows"][0]
            assert del_o1["target_lemma"] == "Heim"
            assert del_o1["restore"][0]["id"] == ord_haus["id"]
            assert del_o1["restore"][0]["lemma"] == "Heim"
            assert del_o1["restore"][0].get("_overview_selected") is True

            # Direct HTTP Undo reversing ONLY deletion flag
            st_o2, pay_o2 = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": ord_zid, "language": "de", "fingerprint": res_o1["fingerprint"],
                    "deltas": [dict(del_o1, value=False)],
                },
            )
            assert st_o2 == 200, (st_o2, pay_o2)
            assert len(_drain(ch_ord)) == 1
            ord_after, ord_ov_after, _ = _step724_http_cold_state(db_path, ord_zid)
            assert ord_after == [dict(ord_haus, lemma="Heim", word_destination="zhilishche"), ord_baum]
            assert ord_ov_after == [(1, 0)]

            # 2. Identified HTTP /session/save + /session/save-receipt + duplicate + restore_receipt -- R2b/R2g
            rcpt_before, _, _ = _step724_http_cold_state(db_path, rcpt_zid)
            rcpt_haus = [w for w in rcpt_before if w["lemma"] == "Haus"][0]
            rcpt_baum = [w for w in rcpt_before if w["lemma"] == "Baum"][0]
            req_del = f"{now_ts:010d}-{'1' * 32}"
            rcpt_deltas = [
                {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                 "column": "WordSource", "value": "Heim"},
                {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                 "column": "_delete", "value": True},
            ]
            del_body = {
                "session_zid": rcpt_zid, "language": "de", "save_request_id": req_del,
                "deltas": copy.deepcopy(rcpt_deltas),
            }
            st_r1, pay_r1 = _post_json(env.port, "/session/save", del_body)
            assert st_r1 == 200, (st_r1, pay_r1)
            res_r1 = pay_r1.get("data", pay_r1)
            evs_r1 = _drain(ch_rcpt)
            assert len(evs_r1) == 1
            assert [d["target_lemma"] for d in evs_r1[0]["deltas"]] == ["Haus", "Haus"]
            del_r1 = res_r1["deleted_rows"][0]
            assert "row_id" not in del_r1
            assert del_r1["target_lemma"] == "Heim"
            assert del_r1["restore"][0]["id"] == rcpt_haus["id"]
            assert del_r1["restore"][0]["lemma"] == "Heim"
            assert del_r1["restore"][0].get("_overview_selected") is True

            words_del, ov_del, rcpts_del = _step724_http_cold_state(db_path, rcpt_zid)
            assert words_del == [rcpt_baum] and ov_del == []
            assert len(rcpts_del) == 1 and json.loads(rcpts_del[0]["outcome"]) == res_r1

            # Committed lookup and exact duplicate submit return stored outcome once with zero extra events
            st_lk, pay_lk = _post_json(env.port, "/session/save-receipt", del_body)
            assert st_lk == 200 and pay_lk.get("data", pay_lk) == {"status": "committed", "result": res_r1}
            assert _drain(ch_rcpt) == []
            st_dup, pay_dup = _post_json(env.port, "/session/save", del_body)
            assert st_dup == 200 and pay_dup.get("data", pay_dup) == res_r1
            assert _drain(ch_rcpt) == []

            # R2g adverse controls while deleted: zero partial mutations, receipts, revision bumps, or events
            rev_del = env.arbiter._session_revisions.get(rcpt_zid, 0)
            valid_baum_edit = {
                "row_id": 1, "sentence_idx": 2, "token_order": 0, "target_lemma": "Baum",
                "column": "WordDestination", "value": "must-rollback",
            }
            # Seed an expired receipt for rcpt_zid and a valid committed receipt on other_zid
            other_req = f"{now_ts:010d}-{'2' * 32}"
            st_oth, _ = _post_json(
                env.port, "/session/save",
                {
                    "session_zid": other_zid, "language": "de", "save_request_id": other_req,
                    "deltas": [
                        {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                         "column": "WordSource", "value": "Heim"},
                        {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                         "column": "_delete", "value": True},
                    ],
                },
            )
            assert st_oth == 200
            exp_req = f"{(now_ts - 90000):010d}-{'3' * 32}"
            with sqlite3.connect(str(db_path)) as conn:
                conn.execute(
                    "INSERT INTO save_receipts VALUES (?, ?, ?, ?, ?)",
                    (exp_req, rcpt_zid, "d" * 64, now_ts - 10, json.dumps(res_r1)),
                )
                conn.commit()
            _, _, rcpts_with_exp = _step724_http_cold_state(db_path, rcpt_zid)

            adverse_cases = [
                # Reused request_id with different payload (digest mismatch)
                (409, "ROW_STALE", dict(del_body, deltas=[{
                    "row_id": 1, "sentence_idx": 2, "token_order": 0, "target_lemma": "Baum",
                    "column": "_delete", "value": True,
                }])),
                # Reused request_id with different session_zid
                (409, "ROW_STALE", dict(del_body, session_zid=other_zid)),
                # restore_receipt with old lemma "Haus"
                (409, "ROW_STALE", {
                    "session_zid": rcpt_zid, "language": "de",
                    "save_request_id": f"{now_ts:010d}-{'4' * 32}",
                    "deltas": [valid_baum_edit, {
                        "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                        "column": "_delete", "value": False, "restore_receipt": req_del,
                    }],
                }),
                # Mixed restore + restore_receipt
                (400, "INVALID_PAYLOAD", {
                    "session_zid": rcpt_zid, "language": "de",
                    "save_request_id": f"{now_ts:010d}-{'5' * 32}",
                    "deltas": [valid_baum_edit, {
                        "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Heim",
                        "column": "_delete", "value": False, "restore_receipt": req_del,
                        "restore": del_r1["restore"],
                    }],
                }),
                # Contradictory word_id on restore_receipt
                (400, "INVALID_PAYLOAD", {
                    "session_zid": rcpt_zid, "language": "de",
                    "save_request_id": f"{now_ts:010d}-{'6' * 32}",
                    "deltas": [valid_baum_edit, {
                        "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Heim",
                        "word_id": int(rcpt_baum["id"]), "column": "_delete", "value": False,
                        "restore_receipt": req_del,
                    }],
                }),
                # restore_receipt without save_request_id
                (400, "INVALID_PAYLOAD", {
                    "session_zid": rcpt_zid, "language": "de",
                    "deltas": [valid_baum_edit, {
                        "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Heim",
                        "column": "_delete", "value": False, "restore_receipt": req_del,
                    }],
                }),
                # restore_receipt from another session
                (409, "ROW_STALE", {
                    "session_zid": rcpt_zid, "language": "de",
                    "save_request_id": f"{now_ts:010d}-{'7' * 32}",
                    "deltas": [valid_baum_edit, {
                        "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Heim",
                        "column": "_delete", "value": False, "restore_receipt": other_req,
                    }],
                }),
                # restore_receipt referencing expired receipt
                (409, "ROW_STALE", {
                    "session_zid": rcpt_zid, "language": "de",
                    "save_request_id": f"{now_ts:010d}-{'8' * 32}",
                    "deltas": [valid_baum_edit, {
                        "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Heim",
                        "column": "_delete", "value": False, "restore_receipt": exp_req,
                    }],
                }),
                # Blank post-rename qualified delete fails before commit with zero receipt/event
                (400, "INVALID_PAYLOAD", {
                    "session_zid": rcpt_zid, "language": "de",
                    "save_request_id": f"{now_ts:010d}-{'9' * 32}",
                    "deltas": [
                        {"row_id": 1, "sentence_idx": 2, "token_order": 0, "target_lemma": "Baum",
                         "column": "WordSource", "value": "   "},
                        {"row_id": 1, "sentence_idx": 2, "token_order": 0, "target_lemma": "Baum",
                         "column": "_delete", "value": True},
                    ],
                }),
            ]
            for exp_st, exp_code, bad_pay in adverse_cases:
                st_b, pay_b = _post_json(env.port, "/session/save", bad_pay)
                assert st_b == exp_st and pay_b.get("error_code") == exp_code, (
                    exp_st, exp_code, st_b, pay_b, bad_pay
                )
                w_now, ov_now, rcpts_now = _step724_http_cold_state(db_path, rcpt_zid)
                assert w_now == [rcpt_baum] and ov_now == []
                assert [r["request_id"] for r in rcpts_now if r["request_id"] != exp_req] == [req_del]
                assert env.arbiter._session_revisions.get(rcpt_zid, 0) == rev_del
                assert _drain(ch_rcpt) == []
            assert len(rcpts_with_exp) == 2

            # Positive R2b Undo via restore_receipt ONLY (target_lemma="Heim", no inline restore)
            req_undo = f"{now_ts:010d}-{'a' * 32}"
            st_u1, pay_u1 = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": rcpt_zid, "language": "de", "save_request_id": req_undo,
                    "fingerprint": res_r1["fingerprint"],
                    "deltas": [{
                        "row_id": 0, "sentence_idx": del_r1["sentence_idx"],
                        "token_order": del_r1["token_order"], "target_lemma": del_r1["target_lemma"],
                        "column": "_delete", "value": False, "restore_receipt": req_del,
                    }],
                },
            )
            assert st_u1 == 200, (st_u1, pay_u1)
            assert len(_drain(ch_rcpt)) == 1
            rcpt_after, rcpt_ov_after, _ = _step724_http_cold_state(db_path, rcpt_zid)
            assert rcpt_after == [dict(rcpt_haus, lemma="Heim"), rcpt_baum]
            assert rcpt_ov_after == [(1, 0)]

            # Replacement-word guard: replaying restore_receipt when Heim already occupies (1, 0) -> 409
            st_rep, pay_rep = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": rcpt_zid, "language": "de",
                    "save_request_id": f"{now_ts:010d}-{'b' * 32}",
                    "deltas": [{
                        "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Heim",
                        "column": "_delete", "value": False, "restore_receipt": req_del,
                    }],
                },
            )
            assert st_rep == 409 and pay_rep.get("error_code") == "ROW_STALE"
            assert _drain(ch_rcpt) == []

            # 3. Shared-token Beim over HTTP with save_request_id + restore_receipt (R2e + R2b)
            beim_0, beim_ov_0, _ = _step724_http_cold_state(db_path, beim_zid)
            assert beim_ov_0 == [(1, 0, "bei")]
            bei_0 = [w for w in beim_0 if w["lemma"] == "bei"][0]
            der_0 = [w for w in beim_0 if w["lemma"] == "der"][0]
            baum_0 = [w for w in beim_0 if w["lemma"] == "Baum"][0]

            beim_req_del = f"{now_ts:010d}-{'c' * 32}"
            st_bd, pay_bd = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": beim_zid, "language": "de", "save_request_id": beim_req_del,
                    "deltas": [
                        {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "bei",
                         "column": "WordSource", "value": "an"},
                        {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "bei",
                         "column": "_delete", "value": True},
                    ],
                },
            )
            assert st_bd == 200, (st_bd, pay_bd)
            res_bd = pay_bd.get("data", pay_bd)
            assert len(_drain(ch_beim)) == 1
            assert res_bd["deleted_rows"][0]["target_lemma"] == "an"
            st_bu, pay_bu = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": beim_zid, "language": "de",
                    "save_request_id": f"{now_ts:010d}-{'d' * 32}",
                    "fingerprint": res_bd["fingerprint"],
                    "deltas": [{
                        "row_id": 0, "sentence_idx": 1, "token_order": 0,
                        "target_lemma": res_bd["deleted_rows"][0]["target_lemma"],
                        "column": "_delete", "value": False, "restore_receipt": beim_req_del,
                    }],
                },
            )
            assert st_bu == 200, (st_bu, pay_bu)
            assert len(_drain(ch_beim)) == 1
            beim_after, beim_ov_after, _ = _step724_http_cold_state(db_path, beim_zid)
            assert beim_after == [dict(bei_0, lemma="an"), der_0, baum_0]
            assert beim_ov_after == [(1, 0, "an")]
        finally:
            events.EventDispatcher.get_instance().unregister(ord_zid, ch_ord)
            events.EventDispatcher.get_instance().unregister(rcpt_zid, ch_rcpt)
            events.EventDispatcher.get_instance().unregister(beim_zid, ch_beim)


def test_save_admission_f1_f2_http_invalid_lemma_and_selection_rejected(tmp_path: Path) -> None:
    """F1/F2 HTTP: POST /session/save rejects blank lemmas and unknown selection tokens atomically with 400."""
    with _reword_world(tmp_path, backend="sqlite") as env:
        db_path = Path(env.paths["sqlite_db_path"])
        owner = "20261228102001"
        rows = [
            ["0", "Haus", "Haus", "dom", "1", "Haus.", "Dom.", "", "", "1"],
            ["0", "Baum", "Baum", "derevo", "2", "Baum.", "Derevo.", "", "", "0"],
        ]
        _step724_http_seed_session(env, owner, rows)
        assert env.adapter.update_word_selection(owner, 0, 0, True, target_sentence_idx=1, overview=True) is True
        ch = events.EventDispatcher.get_instance().register(owner)
        try:
            words_before, ov_before, rcpts_before = _step724_http_cold_state(db_path, owner)
            assert words_before[0]["selected"] == 1 and ov_before == [(1, 0)] and rcpts_before == []

            now_ts = int(time.time())
            bad_f1_req = {
                "session_zid": owner,
                "language": "de",
                "save_request_id": f"{now_ts:010d}-{'1' * 32}",
                "deltas": [
                    {
                        "row_id": 1, "sentence_idx": 2, "token_order": 0, "target_lemma": "Baum",
                        "column": "_delete", "value": True,
                    },
                    {
                        "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                        "column": "WordSource", "value": "",
                    },
                ],
            }
            st1, pay1 = _post_json(env.port, "/session/save", bad_f1_req)
            assert st1 == 400 and pay1.get("error_code") == "INVALID_PAYLOAD", (st1, pay1)
            assert _drain(ch) == []
            assert _step724_http_cold_state(db_path, owner) == (words_before, ov_before, rcpts_before)

            for bad_sel in ("oops", 2, "   "):
                st2, pay2 = _post_json(
                    env.port,
                    "/session/save",
                    {
                        "session_zid": owner,
                        "language": "de",
                        "deltas": [{
                            "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                            "column": "DeskSelected", "value": bad_sel,
                        }],
                    },
                )
                assert st2 == 400 and pay2.get("error_code") == "INVALID_PAYLOAD", (bad_sel, st2, pay2)
                assert _drain(ch) == []
                words_now, ov_now, rcpts_now = _step724_http_cold_state(db_path, owner)
                assert (words_now, ov_now, rcpts_now) == (words_before, ov_before, rcpts_before)
                assert words_now[0]["selected"] == 1
        finally:
            events.EventDispatcher.get_instance().unregister(owner, ch)


def test_save_admission_f1_f2_http_valid_and_auth_precedence_controls(tmp_path: Path) -> None:
    """F1/F2 HTTP positive controls: 403 auth precedes payload checks; valid rename, empty translation, clear work."""
    with _reword_world(tmp_path, backend="sqlite") as env:
        db_path = Path(env.paths["sqlite_db_path"])
        owner = "20261228102002"
        rows = [
            ["0", "Haus", "Haus", "dom", "1", "Haus.", "Dom.", "", "", "1"],
            ["0", "Baum", "Baum", "derevo", "2", "Baum.", "Derevo.", "", "", "0"],
        ]
        _step724_http_seed_session(env, owner, rows)
        words_before, ov_before, rcpts_before = _step724_http_cold_state(db_path, owner)

        st_auth, pay_auth = _post_json(
            env.port,
            "/session/save",
            {
                "session_zid": owner,
                "language": "de",
                "deltas": [{
                    "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                    "column": "WordSource", "value": "",
                }],
            },
            token="wrong-token",
        )
        assert st_auth == 403 and pay_auth.get("error_code") == "UNAUTHORIZED", (st_auth, pay_auth)
        assert _step724_http_cold_state(db_path, owner) == (words_before, ov_before, rcpts_before)

        st_ok, pay_ok = _post_json(
            env.port,
            "/session/save",
            {
                "session_zid": owner,
                "language": "de",
                "deltas": [
                    {
                        "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                        "column": "WordSource", "value": "Heim",
                    },
                    {
                        "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                        "column": "WordDestination", "value": "",
                    },
                    {
                        "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                        "column": "DeskSelected", "value": "",
                    },
                ],
            },
        )
        assert st_ok == 200, (st_ok, pay_ok)
        words_after, _, _ = _step724_http_cold_state(db_path, owner)
        assert [(w["lemma"], w["word_destination"], w["selected"]) for w in words_after] == [
            ("Heim", "", 0),
            ("Baum", "derevo", 0),
        ]


def test_save_admission_f8_f9_http_duplicate_and_non_string_rejected(tmp_path: Path) -> None:
    """F8/F9 HTTP: Duplicate ordinary cell edits and non-string text values return HTTP 400 INVALID_PAYLOAD."""
    with _reword_world(tmp_path, backend="sqlite") as env:
        db_path = Path(env.paths["sqlite_db_path"])
        owner = "20261228102003"
        rows = [
            ["0", "Haus", "Haus", "dom", "1", "Haus.", "Dom.", "", "", "1"],
            ["0", "Baum", "Baum", "derevo", "2", "Baum.", "Derevo.", "", "", "0"],
        ]
        _step724_http_seed_session(env, owner, rows)
        ch = events.EventDispatcher.get_instance().register(owner)
        try:
            words_before, ov_before, rcpts_before = _step724_http_cold_state(db_path, owner)
            # F8: duplicate WordSource assignments in one request
            st_dup, pay_dup = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": owner,
                    "language": "de",
                    "deltas": [
                        {
                            "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                            "column": "WordSource", "value": "Heim",
                        },
                        {
                            "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                            "column": "WordSource", "value": "Hof",
                        },
                    ],
                },
            )
            assert st_dup == 400 and pay_dup.get("error_code") == "INVALID_PAYLOAD", (st_dup, pay_dup)
            assert _drain(ch) == []
            assert _step724_http_cold_state(db_path, owner) == (words_before, ov_before, rcpts_before)

            # F9: boolean lemma and object lemma/translation must return 400 INVALID_PAYLOAD (never 200 or 500)
            for col, bad_val in (("WordSource", False), ("WordSource", {}), ("WordDestination", {})):
                st_type, pay_type = _post_json(
                    env.port,
                    "/session/save",
                    {
                        "session_zid": owner,
                        "language": "de",
                        "deltas": [{
                            "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                            "column": col, "value": bad_val,
                        }],
                    },
                )
                assert st_type == 400 and pay_type.get("error_code") == "INVALID_PAYLOAD", (
                    col, bad_val, st_type, pay_type
                )
                assert _drain(ch) == []
                assert _step724_http_cold_state(db_path, owner) == (words_before, ov_before, rcpts_before)
        finally:
            events.EventDispatcher.get_instance().unregister(owner, ch)


def test_save_admission_f10_http_stale_word_id_and_undo_restore_collision(tmp_path: Path) -> None:
    """F10 HTTP: Stale word_id fails closed with zero SSE/receipts; Undo-restore sibling collision returns HTTP 409."""
    with _reword_world(tmp_path, backend="sqlite") as env:
        db_path = Path(env.paths["sqlite_db_path"])
        beim_rows = [
            ["0", "Beim", "bei", "u", "1", "Beim Haus.", "U doma.", "", "", "0"],
            ["0", "Beim", "der", "etot", "1", "Beim Haus.", "U doma.", "", "", "0"],
            ["0", "Baum", "Baum", "derevo", "2", "Der Baum.", "Derevo.", "", "", "0"],
        ]

        # Part A: Stale word_id on Edit, identified Delete, Child Select, and Overview Select after name reuse
        owner_a = "20261228102010"
        _step724_http_seed_session(env, owner_a, beim_rows)
        assert env.adapter.update_word_selection(
            owner_a, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="der"
        )
        words_a0, _, _ = _step724_http_cold_state(db_path, owner_a)
        id_bei, id_der = words_a0[0]["id"], words_a0[1]["id"]
        ch_a = events.EventDispatcher.get_instance().register(owner_a)
        try:
            st_r1, _ = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": owner_a, "language": "de",
                    "deltas": [{
                        "row_id": 0, "word_id": id_bei, "sentence_idx": 1, "token_order": 0,
                        "target_lemma": "bei", "column": "WordSource", "value": "neben",
                    }],
                },
            )
            st_r2, _ = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": owner_a, "language": "de",
                    "deltas": [{
                        "row_id": 1, "word_id": id_der, "sentence_idx": 1, "token_order": 0,
                        "target_lemma": "der", "column": "WordSource", "value": "bei",
                    }],
                },
            )
            assert st_r1 == 200 and st_r2 == 200
            _drain(ch_a)
            snap_a = _step724_http_cold_state(db_path, owner_a)
            now_ts = int(time.time())
            stale_requests = [
                {
                    "session_zid": owner_a, "language": "de",
                    "deltas": [{
                        "row_id": 0, "word_id": id_bei, "sentence_idx": 1, "token_order": 0,
                        "target_lemma": "bei", "column": "WordDestination", "value": "stale-edit",
                    }],
                },
                {
                    "session_zid": owner_a, "language": "de",
                    "save_request_id": f"{now_ts:010d}-{'2' * 32}",
                    "deltas": [{
                        "row_id": 0, "word_id": id_bei, "sentence_idx": 1, "token_order": 0,
                        "target_lemma": "bei", "column": "_delete", "value": True,
                    }],
                },
                {
                    "session_zid": owner_a, "language": "de",
                    "deltas": [{
                        "row_id": 0, "word_id": id_bei, "sentence_idx": 1, "token_order": 0,
                        "target_lemma": "bei", "column": "DeskSelected", "value": "1",
                    }],
                },
                {
                    "session_zid": owner_a, "language": "de",
                    "deltas": [{
                        "row_id": 0, "word_id": id_bei, "sentence_idx": 0, "target_sentence_idx": 1,
                        "token_order": 0, "overview": True, "target_lemma": "bei",
                        "column": "DeskSelected", "value": "",
                    }],
                },
            ]
            for req in stale_requests:
                st_s, pay_s = _post_json(env.port, "/session/save", req)
                assert st_s in (400, 409), (req, st_s, pay_s)
                assert _drain(ch_a) == []
                assert _step724_http_cold_state(db_path, owner_a) == snap_a

            # Fresh correctly targeted control updates ONLY word 2 (id_der)
            st_ok, pay_ok = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": owner_a, "language": "de",
                    "deltas": [{
                        "row_id": 1, "word_id": id_der, "sentence_idx": 1, "token_order": 0,
                        "target_lemma": "bei", "column": "WordDestination", "value": "fresh-ok",
                    }],
                },
            )
            assert st_ok == 200, (st_ok, pay_ok)
            assert len(_drain(ch_a)) == 1
            words_a_end, _, _ = _step724_http_cold_state(db_path, owner_a)
            assert [(w["id"], w["lemma"], w["word_destination"]) for w in words_a_end[:2]] == [
                (id_bei, "neben", "u"),
                (id_der, "bei", "fresh-ok"),
            ]
        finally:
            events.EventDispatcher.get_instance().unregister(owner_a, ch_a)

        # Part B: Undo-restore sibling collision returns HTTP 409 ROW_STALE (both restore_receipt and inline restore)
        owner_b = "20261228102011"
        _step724_http_seed_session(env, owner_b, beim_rows)
        assert env.adapter.update_word_selection(
            owner_b, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="der"
        )
        words_b0, _, _ = _step724_http_cold_state(db_path, owner_b)
        b_id_bei, b_id_der = words_b0[0]["id"], words_b0[1]["id"]
        ch_b = events.EventDispatcher.get_instance().register(owner_b)
        try:
            now_ts = int(time.time())
            req_del = f"{now_ts:010d}-{'3' * 32}"
            st_del, pay_del = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": owner_b, "language": "de", "save_request_id": req_del,
                    "deltas": [{
                        "row_id": 0, "word_id": b_id_bei, "sentence_idx": 1, "token_order": 0,
                        "target_lemma": "bei", "column": "_delete", "value": True,
                    }],
                },
            )
            assert st_del == 200, (st_del, pay_del)
            inline_restore = pay_del["data"]["deleted_rows"][0]["restore"]

            st_ren, pay_ren = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": owner_b, "language": "de",
                    "deltas": [{
                        "row_id": 0, "word_id": b_id_der, "sentence_idx": 1, "token_order": 0,
                        "target_lemma": "der", "column": "WordSource", "value": "bei",
                    }],
                },
            )
            assert st_ren == 200, (st_ren, pay_ren)
            _drain(ch_b)
            before_undo = _step724_http_cold_state(db_path, owner_b)
            assert [(w["id"], w["lemma"]) for w in before_undo[0]] == [(b_id_der, "bei"), (words_b0[2]["id"], "Baum")]
            assert before_undo[1] == [(1, 0)]

            # 1) Receipt-backed Undo restore colliding with reassigned sibling -> HTTP 409 ROW_STALE
            st_u1, pay_u1 = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": owner_b, "language": "de",
                    "save_request_id": f"{now_ts:010d}-{'4' * 32}",
                    "deltas": [{
                        "row_id": 0, "word_id": b_id_bei, "sentence_idx": 1, "token_order": 0,
                        "target_lemma": "bei", "column": "_delete", "value": False,
                        "restore_receipt": req_del,
                    }],
                },
            )
            assert st_u1 == 409 and pay_u1.get("error_code") == "ROW_STALE", (st_u1, pay_u1)
            assert _drain(ch_b) == []
            assert _step724_http_cold_state(db_path, owner_b) == before_undo

            # 2) Inline-restore Undo colliding with reassigned sibling -> HTTP 409 ROW_STALE (never 500)
            st_u2, pay_u2 = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": owner_b, "language": "de",
                    "deltas": [{
                        "row_id": 0, "word_id": b_id_bei, "sentence_idx": 1, "token_order": 0,
                        "target_lemma": "bei", "column": "_delete", "value": False,
                        "restore": inline_restore,
                    }],
                },
            )
            assert st_u2 == 409 and pay_u2.get("error_code") == "ROW_STALE", (st_u2, pay_u2)
            assert _drain(ch_b) == []
            assert _step724_http_cold_state(db_path, owner_b) == before_undo
        finally:
            events.EventDispatcher.get_instance().unregister(owner_b, ch_b)


def test_save_admission_f14_http_same_view_write_ordering(tmp_path: Path) -> None:
    """F14 HTTP: Superseded lower client_save_seq from same client_id cannot overwrite newer committed value."""
    with _reword_world(tmp_path, backend="sqlite") as env:
        db_path = Path(env.paths["sqlite_db_path"])
        owner1 = "20261228102014"
        owner2 = "20261228102015"
        rows = [
            ["0", "Haus", "Haus", "dom", "1", "Haus.", "Dom.", "", "", "0"],
            ["0", "Baum", "Baum", "derevo", "2", "Baum.", "Derevo.", "", "", "0"],
        ]
        _step724_http_seed_session(env, owner1, rows)
        _step724_http_seed_session(env, owner2, rows)
        ch1 = events.EventDispatcher.get_instance().register(owner1)
        try:
            # 1. Inverted delivery: seq=2 (newer close/edit) arrives before seq=1 (older manual Save)
            st_new, pay_new = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": owner1, "language": "de",
                    "client_id": "view-alpha", "client_save_seq": 2,
                    "deltas": [{
                        "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                        "column": "WordDestination", "value": "newest-draft",
                    }],
                },
            )
            assert st_new == 200, (st_new, pay_new)
            assert len(_drain(ch1)) == 1
            assert _step724_http_cold_state(db_path, owner1)[0][0]["word_destination"] == "newest-draft"

            st_old, pay_old = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": owner1, "language": "de",
                    "client_id": "view-alpha", "client_save_seq": 1,
                    "deltas": [{
                        "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                        "column": "WordDestination", "value": "original-draft",
                    }],
                },
            )
            assert st_old == 409 and pay_old.get("error_code") == "ROW_STALE", (st_old, pay_old)
            assert _drain(ch1) == []
            assert _step724_http_cold_state(db_path, owner1)[0][0]["word_destination"] == "newest-draft"

            # 2. Forward order on same client (seq=3 -> seq=4) advances normally
            st_3, _ = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": owner1, "language": "de",
                    "client_id": "view-alpha", "client_save_seq": 3,
                    "deltas": [{
                        "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                        "column": "WordDestination", "value": "step-3",
                    }],
                },
            )
            st_4, _ = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": owner1, "language": "de",
                    "client_id": "view-alpha", "client_save_seq": 4,
                    "deltas": [{
                        "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                        "column": "WordDestination", "value": "step-4",
                    }],
                },
            )
            assert st_3 == 200 and st_4 == 200
            assert _step724_http_cold_state(db_path, owner1)[0][0]["word_destination"] == "step-4"

            # 3. Independent session control: same client_id starting at seq=1 on owner2 is unaffected
            st_o2, pay_o2 = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": owner2, "language": "de",
                    "client_id": "view-alpha", "client_save_seq": 1,
                    "deltas": [{
                        "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                        "column": "WordDestination", "value": "other-session-ok",
                    }],
                },
            )
            assert st_o2 == 200, (st_o2, pay_o2)
            assert _step724_http_cold_state(db_path, owner2)[0][0]["word_destination"] == "other-session-ok"
        finally:
            events.EventDispatcher.get_instance().unregister(owner1, ch1)


def test_save_admission_f16_http_concurrent_same_field_conflict_and_controls(tmp_path: Path) -> None:
    """F16 HTTP (owner-locked): Stale same-field write returns 409 ROW_STALE; independent fields/sessions succeed."""
    with _reword_world(tmp_path, backend="sqlite") as env:
        db_path = Path(env.paths["sqlite_db_path"])
        owner1 = "20261228102016"
        owner2 = "20261228102017"
        rows = [
            ["0", "Haus", "Haus", "dom", "1", "Haus.", "Dom.", "", "", "0"],
            ["0", "Baum", "Baum", "derevo", "2", "Baum.", "Derevo.", "", "", "0"],
        ]
        _step724_http_seed_session(env, owner1, rows)
        _step724_http_seed_session(env, owner2, rows)
        w1 = _step724_http_cold_state(db_path, owner1)[0]
        id_haus, id_baum = w1[0]["id"], w1[1]["id"]
        ch1 = events.EventDispatcher.get_instance().register(owner1)
        try:
            # View A commits written-A from shared baseline 'dom'
            st_a, pay_a = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": owner1, "language": "de",
                    "deltas": [{
                        "row_id": 0, "word_id": id_haus, "sentence_idx": 1, "token_order": 0,
                        "target_lemma": "Haus", "column": "WordDestination",
                        "value": "written-A", "expected_value": "dom",
                    }],
                },
            )
            assert st_a == 200, (st_a, pay_a)
            _drain(ch1)

            # View B submits stale divergent draft-B expecting old baseline 'dom' -> 409 ROW_STALE
            st_b, pay_b = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": owner1, "language": "de",
                    "deltas": [{
                        "row_id": 0, "word_id": id_haus, "sentence_idx": 1, "token_order": 0,
                        "target_lemma": "Haus", "column": "WordDestination",
                        "value": "draft-B", "expected_value": "dom",
                    }],
                },
            )
            assert st_b == 409 and pay_b.get("error_code") == "ROW_STALE", (st_b, pay_b)
            assert _drain(ch1) == []
            assert _step724_http_cold_state(db_path, owner1)[0][0]["word_destination"] == "written-A"

            # View B stale Undo (expecting 'draft-B', writing 'dom') -> also 409 ROW_STALE
            st_bu, pay_bu = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": owner1, "language": "de",
                    "deltas": [{
                        "row_id": 0, "word_id": id_haus, "sentence_idx": 1, "token_order": 0,
                        "target_lemma": "Haus", "column": "WordDestination",
                        "value": "dom", "expected_value": "draft-B",
                    }],
                },
            )
            assert st_bu == 409 and pay_bu.get("error_code") == "ROW_STALE", (st_bu, pay_bu)
            assert _drain(ch1) == []
            assert _step724_http_cold_state(db_path, owner1)[0][0]["word_destination"] == "written-A"

            # Positive control 1: Independent field on same word (WordSource) and on sibling word (Baum) succeed
            st_ind, pay_ind = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": owner1, "language": "de",
                    "deltas": [
                        {
                            "row_id": 0, "word_id": id_haus, "sentence_idx": 1, "token_order": 0,
                            "target_lemma": "Haus", "column": "WordSource",
                            "value": "Heim", "expected_value": "Haus",
                        },
                        {
                            "row_id": 1, "word_id": id_baum, "sentence_idx": 2, "token_order": 0,
                            "target_lemma": "Baum", "column": "WordDestination",
                            "value": "tree-B", "expected_value": "derevo",
                        },
                    ],
                },
            )
            assert st_ind == 200, (st_ind, pay_ind)
            after_ind = _step724_http_cold_state(db_path, owner1)[0]
            assert [(w["lemma"], w["word_destination"]) for w in after_ind] == [
                ("Heim", "written-A"),
                ("Baum", "tree-B"),
            ]

            # Positive control 2: Independent session succeeds without cross-session interference
            st_s2, pay_s2 = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": owner2, "language": "de",
                    "deltas": [{
                        "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                        "column": "WordDestination", "value": "other-dom", "expected_value": "dom",
                    }],
                },
            )
            assert st_s2 == 200, (st_s2, pay_s2)
            assert _step724_http_cold_state(db_path, owner2)[0][0]["word_destination"] == "other-dom"
        finally:
            events.EventDispatcher.get_instance().unregister(owner1, ch1)


def test_save_admission_f19_http_reword_ownership_and_shifted_batch_rejection(tmp_path: Path) -> None:
    """F19 HTTP RED: Stale/mixed word_id targets reject before provider; in-flight replacement protects sibling."""
    with _reword_world(tmp_path, backend="sqlite", provider="deepl") as env:
        db_path = Path(env.paths["sqlite_db_path"])

        # 1. Stale single & mixed valid+stale batch after name reuse (bei -> neben, der -> bei)
        zid1 = "20261228151220"
        beim_rows = [
            ["0", "Beim", "bei", "pri", "1", "Beim Haus.", "U doma.", "", "", "0"],
            ["0", "Beim", "der", "art", "1", "Beim Haus.", "U doma.", "", "", "0"],
            ["1", "Haus", "Haus", "dom", "1", "Beim Haus.", "U doma.", "", "", "0"],
            ["0", "Baum", "Baum", "derevo", "2", "Der Baum.", "Derevo.", "", "", "0"],
        ]
        _step724_http_seed_session(env, zid1, beim_rows)
        w1 = _step724_http_cold_state(db_path, zid1)[0]
        id_bei, id_der, id_haus = w1[0]["id"], w1[1]["id"], w1[2]["id"]

        for wid, old_l, new_l, rid in ((id_bei, "bei", "neben", 0), (id_der, "der", "bei", 1)):
            st_r, pay_r = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": zid1, "language": "de",
                    "deltas": [{
                        "row_id": rid, "word_id": wid, "sentence_idx": 1, "token_order": 0,
                        "target_lemma": old_l, "column": "WordSource", "value": new_l,
                    }],
                },
            )
            assert st_r == 200, (st_r, pay_r)

        env.trans_twin.requests.clear()
        before_snap = _step724_http_cold_state(db_path, zid1)[0]
        # Stale target referencing old word_id id_bei with reused lemma 'bei' -> MUST refuse with 0 provider calls
        st_stale, pay_stale = _post_json(
            env.port,
            "/session/reword",
            {
                "session_zid": zid1, "language": "de", "sentence_idx": 1,
                "target_coordinates": [{
                    "sentence_idx": 1, "token_order": 0, "target_lemma": "bei", "word_id": id_bei,
                }],
            },
        )
        assert st_stale in (400, 409), (st_stale, pay_stale)
        assert env.trans_twin.requests == [], f"Provider called on stale Re-word: {env.trans_twin.requests}"
        assert _step724_http_cold_state(db_path, zid1)[0] == before_snap

        # Mixed valid (Haus) + stale (bei/id_bei) batch -> entire batch fails before provider work
        st_mix, pay_mix = _post_json(
            env.port,
            "/session/reword",
            {
                "session_zid": zid1, "language": "de", "sentence_idx": 1,
                "target_coordinates": [
                    {"sentence_idx": 1, "token_order": 1, "target_lemma": "Haus", "word_id": id_haus},
                    {"sentence_idx": 1, "token_order": 0, "target_lemma": "bei", "word_id": id_bei},
                ],
            },
        )
        assert st_mix in (400, 409), (st_mix, pay_mix)
        assert env.trans_twin.requests == []
        assert _step724_http_cold_state(db_path, zid1)[0] == before_snap

        # 2. Target reassigned while provider call is in flight -> late result cannot overwrite replacement sibling
        zid2 = "20261228151221"
        _step724_http_seed_session(env, zid2, beim_rows)
        w2 = _step724_http_cold_state(db_path, zid2)[0]
        id2_bei, id2_der, id2_haus = w2[0]["id"], w2[1]["id"], w2[2]["id"]

        entered = threading.Event()
        release = threading.Event()
        orig_fn = env.trans_twin._translate_fn

        def _gated(provider: str, text: str, src: str, tgt: str) -> str:
            entered.set()
            release.wait(10.0)
            return f"{provider}: {text}"

        env.trans_twin._translate_fn = _gated
        out_rw: list[tuple[int, dict[str, Any]]] = []
        try:
            t_rw = threading.Thread(
                target=lambda: out_rw.append(
                    _post_json(
                        env.port,
                        "/session/reword",
                        {
                            "session_zid": zid2, "language": "de", "sentence_idx": 1, "row_ids": [0],
                            "target_coordinates": [{
                                "sentence_idx": 1, "token_order": 0, "target_lemma": "bei", "word_id": id2_bei,
                            }],
                        },
                    )
                )
            )
            t_rw.start()
            assert entered.wait(5.0), "Re-word did not enter provider"
            for wid, old_l, new_l, rid in ((id2_bei, "bei", "neben", 0), (id2_der, "der", "bei", 1)):
                st_c, _ = _post_json(
                    env.port,
                    "/session/save",
                    {
                        "session_zid": zid2, "language": "de",
                        "deltas": [{
                            "row_id": rid, "word_id": wid, "sentence_idx": 1, "token_order": 0,
                            "target_lemma": old_l, "column": "WordSource", "value": new_l,
                        }],
                    },
                )
                assert st_c == 200
            release.set()
            t_rw.join(timeout=10.0)
        finally:
            release.set()
            env.trans_twin._translate_fn = orig_fn

        w2_after = _step724_http_cold_state(db_path, zid2)[0]
        assert next(w for w in w2_after if w["id"] == id2_der)["word_destination"] == "art", (
            f"In-flight Re-word overwrote replacement sibling: {w2_after}"
        )
        # Subsequent valid Re-word on Haus still succeeds
        st_sub, pay_sub = _post_json(
            env.port,
            "/session/reword",
            {
                "session_zid": zid2, "language": "de", "sentence_idx": 1, "row_ids": [2],
                "target_coordinates": [{
                    "sentence_idx": 1, "token_order": 1, "target_lemma": "Haus", "word_id": id2_haus,
                }],
            },
        )
        assert st_sub == 200, (st_sub, pay_sub)
        w2_final = _step724_http_cold_state(db_path, zid2)[0]
        assert next(w for w in w2_final if w["id"] == id2_haus)["word_destination"] == "deepl: Haus"

        # 3. Positive controls: post-delete Baum (explicit target_coordinates + coherent legacy row_ids=[0])
        zid3 = "20261228151222"
        rows3 = [
            ["0", "Haus", "Haus", "Haus-orig", "1", "Haus.", "H.", "", "", "0"],
            ["0", "Baum", "Baum", "Baum-orig", "2", "Baum.", "B.", "", "", "0"],
            ["0", "Kind", "Kind", "Kind-orig", "3", "Kind.", "K.", "", "", "0"],
        ]
        _step724_http_seed_session(env, zid3, rows3)
        st_del, _ = _post_json(
            env.port,
            "/session/save",
            {
                "session_zid": zid3, "language": "de",
                "deltas": [{
                    "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                    "column": "_delete", "value": True,
                }],
            },
        )
        assert st_del == 200
        st_leg, pay_leg = _post_json(
            env.port, "/session/reword", {"session_zid": zid3, "language": "de", "sentence_idx": 2, "row_ids": [0]}
        )
        assert st_leg == 200, (st_leg, pay_leg)
        w3_after = _step724_http_cold_state(db_path, zid3)[0]
        assert [(w["lemma"], w["word_destination"]) for w in w3_after] == [
            ("Baum", "deepl: Baum"),
            ("Kind", "Kind-orig"),
        ]


def test_save_admission_f20_http_retry_ownership_and_late_result_protection(tmp_path: Path) -> None:
    """F20 HTTP RED: Stale Retry word_id rejects before provider; late Retry protects manual fix & replacement."""
    with _reword_world(tmp_path, backend="sqlite", provider="google") as env:
        db_path = Path(env.paths["sqlite_db_path"])
        beim_failed = [
            ["0", "Beim", "bei", "[Error: 429 Too Many Requests]", "1", "Beim Haus.", "U doma.", "", "", "0"],
            ["0", "Beim", "der", "art", "1", "Beim Haus.", "U doma.", "", "", "0"],
            ["1", "Haus", "Haus", "dom", "1", "Beim Haus.", "U doma.", "", "", "0"],
        ]

        # 1. Stale Retry after name reuse (bei -> neben, der -> bei) rejects before provider work
        zid1 = "20261228151420"
        _step724_http_seed_session(env, zid1, beim_failed)
        w1 = _step724_http_cold_state(db_path, zid1)[0]
        id_bei, id_der = w1[0]["id"], w1[1]["id"]
        for wid, old_l, new_l, rid in ((id_bei, "bei", "neben", 0), (id_der, "der", "bei", 1)):
            st_r, _ = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": zid1, "language": "de",
                    "deltas": [{
                        "row_id": rid, "word_id": wid, "sentence_idx": 1, "token_order": 0,
                        "target_lemma": old_l, "column": "WordSource", "value": new_l,
                    }],
                },
            )
            assert st_r == 200

        env.trans_twin.requests.clear()
        snap1 = _step724_http_cold_state(db_path, zid1)[0]
        st_stale, pay_stale = _post_json(
            env.port,
            "/session/retry",
            {
                "session_zid": zid1, "language": "de", "target_lang": "ru",
                "target_coordinates": [{
                    "sentence_idx": 1, "token_order": 0, "target_lemma": "bei", "word_id": id_bei,
                }],
            },
        )
        assert st_stale in (400, 409), (st_stale, pay_stale)
        assert env.trans_twin.requests == [], f"Provider called on stale Retry: {env.trans_twin.requests}"
        assert _step724_http_cold_state(db_path, zid1)[0] == snap1

        # 2. Valid Retry control repairs ONLY unchanged failed bei and preserves healthy der
        zid2 = "20261228151421"
        _step724_http_seed_session(env, zid2, beim_failed)
        w2 = _step724_http_cold_state(db_path, zid2)[0]
        id2_bei, id2_der = w2[0]["id"], w2[1]["id"]
        env.trans_twin.requests.clear()
        st_ok, pay_ok = _post_json(
            env.port,
            "/session/retry",
            {
                "session_zid": zid2, "language": "de", "target_lang": "ru",
                "target_coordinates": [{
                    "sentence_idx": 1, "token_order": 0, "target_lemma": "bei", "word_id": id2_bei,
                }],
            },
        )
        assert st_ok == 200, (st_ok, pay_ok)
        assert len(env.trans_twin.requests) == 1
        w2_after = _step724_http_cold_state(db_path, zid2)[0]
        assert "[Error:" not in next(w for w in w2_after if w["id"] == id2_bei)["word_destination"]
        assert next(w for w in w2_after if w["id"] == id2_der)["word_destination"] == "art"

        # 3. Manual correction saved while Retry provider is in flight MUST NOT be overwritten
        zid3 = "20261228151422"
        _step724_http_seed_session(env, zid3, beim_failed)
        w3 = _step724_http_cold_state(db_path, zid3)[0]
        id3_bei, id3_der = w3[0]["id"], w3[1]["id"]
        entered = threading.Event()
        release = threading.Event()
        orig_fn = env.trans_twin._translate_fn

        def _gated_retry(provider: str, text: str, src: str, tgt: str) -> str:
            entered.set()
            release.wait(10.0)
            return f"{provider}: {text}"

        env.trans_twin._translate_fn = _gated_retry
        retry_out: list[tuple[int, dict[str, Any]]] = []
        try:
            t_rt = threading.Thread(
                target=lambda: retry_out.append(
                    _post_json(
                        env.port,
                        "/session/retry",
                        {
                            "session_zid": zid3, "language": "de", "target_lang": "ru",
                            "target_coordinates": [{
                                "sentence_idx": 1, "token_order": 0, "target_lemma": "bei", "word_id": id3_bei,
                            }],
                        },
                    )
                )
            )
            t_rt.start()
            assert entered.wait(5.0), "Retry did not enter provider"
            st_man, _ = _post_json(
                env.port,
                "/session/save",
                {
                    "session_zid": zid3, "language": "de",
                    "deltas": [{
                        "row_id": 0, "word_id": id3_bei, "sentence_idx": 1, "token_order": 0,
                        "target_lemma": "bei", "column": "WordDestination", "value": "manual-override",
                    }],
                },
            )
            assert st_man == 200
            release.set()
            t_rt.join(timeout=10.0)
        finally:
            release.set()
            env.trans_twin._translate_fn = orig_fn

        w3_after = _step724_http_cold_state(db_path, zid3)[0]
        assert next(w for w in w3_after if w["id"] == id3_bei)["word_destination"] == "manual-override", (
            f"F20: Late Retry overwrote manual override: {w3_after}"
        )
        assert next(w for w in w3_after if w["id"] == id3_der)["word_destination"] == "art"


# =============================================================================
# Phase 1D (Tasks 1.15-1.16): F21/F22 Re-text Ordering & F24/D14 Failover/Preference
# =============================================================================


@pytest.mark.parametrize("backend", ["sqlite", "tsv"])
def test_save_admission_f21_f22_http_retext_admission_order_sqlite_and_tsv(
    tmp_path: Path, backend: str
) -> None:
    """F21/F22 HTTP RED: Latest admitted Re-text wins across SQLite & TSV dual destinations + monotonic retext_seq."""
    from concurrent.futures import ThreadPoolExecutor

    real_mapping_text = (ROOT_DIR / "anki-mapping.ini").read_text(encoding="utf-8")
    real_mapping = desk.load_anki_mapping(ROOT_DIR / "anki-mapping.ini")
    headers_92 = list(real_mapping["fields"].keys())
    zid = "20261228164151" if backend == "sqlite" else "20261228164152"
    specs = [
        ("1", "Haus", "house", "Haus eins.", "OldMain1", "OldPad1"),
        ("2", "Baum", "tree", "Baum zwei.", "OldMain2", "OldPad2"),
    ]

    first_entered = threading.Event()
    release_first = threading.Event()
    guard = threading.Lock()
    invocations: list[str] = []

    def _gated_translate(provider: str, text: str, _src: str, _tgt: str) -> str:
        with guard:
            invocations.append(provider)
            call_num = len(invocations)
        if call_num == 1:
            first_entered.set()
            assert release_first.wait(timeout=10.0), "Timed out waiting to release first Re-text provider"
        tag = f"V{call_num}"
        return "\n".join(f"{tag} {provider}: {line}" for line in text.splitlines())

    def _expected_dual(tag: str) -> dict[int, tuple[str, str]]:
        m1 = f"{tag} google: Haus eins."
        m2 = f"{tag} google: Baum zwei."
        padded = desk.pad_translated_sentences([m1, m2], words_before=1, words_after=1, max_words=0)
        assert padded[0] != m1 and padded[1] != m2
        return {1: (m1, padded[0]), 2: (m2, padded[1])}

    with _reword_world(
        tmp_path,
        backend=backend,
        mapping_text=real_mapping_text,
        seed_default=False,
        failover_strategy="strict",
        text_chain="google",
    ) as env:
        env.trans_twin._translate_fn = _gated_translate
        env.config.set("settings", "anki_context_mode", "both")
        env.config.set("settings", "anki_translated_context_words_before", "1")
        env.config.set("settings", "anki_translated_context_words_after", "1")
        _seed_real_92col_session(env, zid, headers_92, specs, text="Haus eins.\nBaum zwei.")
        if backend == "tsv":
            env.tsv_path(zid).with_suffix(".txt").write_text("Haus eins.\nBaum zwei.", encoding="utf-8")

        if backend == "sqlite":
            before_words = [
                (w["id"], w["lemma"], w["word_destination"], w["selected"])
                for w in env.adapter.db.get_words_by_session(zid)
            ]

        sse_ch = env.subscribe(zid)

        def _send_retext(req_id: str) -> tuple[int, dict[str, Any]]:
            return _post_json(
                env.port,
                "/session/retext",
                {
                    "session_zid": zid,
                    "language": "de",
                    "text_mode": "multi",
                    "retext_request_id": req_id,
                },
            )

        with ThreadPoolExecutor(max_workers=1) as pool:
            fut_old = pool.submit(_send_retext, "early:1")
            try:
                assert first_entered.wait(timeout=5.0), "First Re-text never entered provider"
                st_new, body_new = _send_retext("later:1")
                assert st_new == 200, (st_new, body_new)
                data_new = body_new["data"]
            finally:
                release_first.set()
            st_old, body_old = fut_old.result(timeout=12.0)

        exp_v2 = _expected_dual("V2")
        # Cold durable storage (both main and padded destinations) MUST retain V2, never V1
        if backend == "sqlite":
            reopened = desk.SqliteStorageAdapter(
                config=env.config,
                resolved_paths=env.paths,
                db_path=env.paths["sqlite_db_path"],
                read_only=True,
            )
            db_sents = {
                s["sentence_index"]: (s["sentence_destination"], s["sentence_destination2"])
                for s in reopened.db.get_sentences_by_session(zid)
            }
            assert db_sents == exp_v2, f"F21 SQLite overwrite by older Re-text: {db_sents}"
            provs = [s.get("text_provenance") for s in reopened.db.get_sentences_by_session(zid)]
            assert provs == ["live:google", "live:google"], provs
            after_words = [
                (w["id"], w["lemma"], w["word_destination"], w["selected"])
                for w in reopened.db.get_words_by_session(zid)
            ]
            assert after_words == before_words
        else:
            _, disk_h, disk_r = desk.load_tsv_rows(env.tsv_path(zid))
            disk_dual = _sentence_cols_by_index(disk_h, disk_r)
            assert disk_dual == exp_v2, f"F21 TSV overwrite by older Re-text: {disk_dual}"

        seq_new = data_new.get("retext_seq")
        assert isinstance(seq_new, int) and not isinstance(seq_new, bool) and seq_new >= 2, (
            f"F21/F22: /session/retext must emit monotonic integer retext_seq >= 2: {data_new}"
        )

        # Warm cache & authoritative /session/status must retain V2 and monotonic retext_seq
        warm = env.arbiter.sessions[zid]
        assert _sentence_cols_by_index(warm["headers"], warm["data_rows"]) == exp_v2
        st_stat, body_stat = _get_json(env.port, f"/session/status?zid={zid}&committed=1")
        assert st_stat == 200, (st_stat, body_stat)
        stat_data = body_stat["data"]
        assert isinstance(stat_data.get("retext_seq"), int) and stat_data["retext_seq"] >= seq_new, stat_data
        assert all("V2 " in s["sentence_destination"] for s in stat_data["sentences"]), stat_data["sentences"]

        # Superseded request MUST NOT publish V1 as latest committed success over HTTP or SSE
        if st_old == 200:
            old_data = body_old.get("data") or {}
            assert old_data.get("status") == "skipped" or all(
                "V1 " not in str(v) for v in (old_data.get("sentences") or {}).values()
            ), f"Superseded Re-text published V1 as committed success: {body_old}"
        else:
            assert st_old in (409,), (st_old, body_old)

        emitted = _drain(sse_ch)
        v1_publishes = [
            ev for ev in emitted
            if ev.get("stage") == "translated_text"
            and ev.get("status") == "success"
            and "V1 " in str(ev.get("translatedText") or ev.get("translated_text") or "")
        ]
        assert v1_publishes == [], f"Superseded Re-text emitted stale V1 SSE success: {v1_publishes}"
        assert invocations == ["google", "google"]


def test_save_admission_f21_f22_http_older_retext_after_newer_failure_and_deleted_session(
    tmp_path: Path,
) -> None:
    """F21 HTTP RED: Older Re-text blocked after newer failure; deleted/trashed mid-flight returns 404 & evicts."""
    from concurrent.futures import ThreadPoolExecutor

    with _reword_world(
        tmp_path,
        backend="sqlite",
        seed_default=False,
        failover_strategy="strict",
        text_chain="google",
    ) as env:
        if not env.config.has_section("translation"):
            env.config.add_section("translation")
        env.config.set("translation", "translation_max_retries", "1")
        db_path = Path(env.paths["sqlite_db_path"])

        # Case 1: Newer accepted Re-text fails (503 strict) while older provider call is still in flight
        zid_fail = "20261228164153"
        env.seed(zid_fail, BASE_ROWS, text="Haus.\nBaum.", text_mode="multi")
        first_entered = threading.Event()
        release_first = threading.Event()
        orig_fn = env.trans_twin._translate_fn

        def _gate_first_fail(provider: str, text: str, _src: str, _tgt: str) -> str:
            first_entered.set()
            assert release_first.wait(timeout=10.0)
            return "\n".join(f"V1_STALE {provider}: {line}" for line in text.splitlines())

        env.trans_twin._translate_fn = _gate_first_fail
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                fut_old = pool.submit(
                    _post_json,
                    env.port,
                    "/session/retext",
                    {"session_zid": zid_fail, "language": "de", "text_mode": "multi", "retext_request_id": "old:f1"},
                )
                try:
                    assert first_entered.wait(timeout=5.0), "Older Re-text did not enter provider"
                    env.trans_twin.set_provider_mode("google", "503")
                    st_new, body_new = _post_json(
                        env.port,
                        "/session/retext",
                        {
                            "session_zid": zid_fail,
                            "language": "de",
                            "text_mode": "multi",
                            "retext_request_id": "new:f2",
                        },
                    )
                    assert st_new >= 400 and body_new["error_code"] == "DESK_FAILED", (st_new, body_new)
                finally:
                    env.trans_twin.set_provider_mode("google", "ok")
                    release_first.set()
                st_old, body_old = fut_old.result(timeout=12.0)
        finally:
            env.trans_twin._translate_fn = orig_fn

        reopened = desk.SqliteStorageAdapter(
            config=env.config, resolved_paths=env.paths, db_path=db_path, read_only=True
        )
        sents_fail = [
            (s["sentence_index"], s["sentence_destination"], s["sentence_destination2"])
            for s in reopened.db.get_sentences_by_session(zid_fail)
        ]
        assert sents_fail == [(1, "Old one.", "Old one."), (2, "Old two.", "Old two.")], (
            f"F21: Superseded older Re-text overwrote durable baseline after newer failure: {sents_fail}"
        )
        assert st_old in (200, 409), (st_old, body_old)
        if st_old == 200:
            assert (body_old.get("data") or {}).get("status") == "skipped", body_old

        # Case 2: Soft-deleted (trashed) AND hard-deleted sessions mid-flight refuse with 404 NOT_FOUND & evict cache
        desk.clear_provider_cooldowns(config=env.config, resolved_paths=env.paths)
        for mode, zid_del in (("soft_delete", "20261228164154"), ("hard_delete", "20261228164155")):
            env.seed(zid_del, BASE_ROWS, text="Haus.\nBaum.", text_mode="multi")
            del_entered = threading.Event()
            del_release = threading.Event()

            def _gate_del(
                provider: str,
                text: str,
                _src: str,
                _tgt: str,
                _ent=del_entered,
                _rel=del_release,
            ) -> str:
                _ent.set()
                assert _rel.wait(timeout=10.0)
                return "\n".join(f"GHOST {provider}: {line}" for line in text.splitlines())

            env.trans_twin._translate_fn = _gate_del
            try:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    fut_del = pool.submit(
                        _post_json,
                        env.port,
                        "/session/retext",
                        {"session_zid": zid_del, "language": "de", "text_mode": "multi"},
                    )
                    try:
                        assert del_entered.wait(timeout=5.0), f"Re-text ({mode}) did not enter provider"
                        if mode == "soft_delete":
                            assert env.adapter.db.soft_delete_session(zid_del) is True
                        else:
                            assert env.adapter.db.delete_session(zid_del) is True
                    finally:
                        del_release.set()
                    st_del, body_del = fut_del.result(timeout=12.0)
            finally:
                env.trans_twin._translate_fn = orig_fn

            assert st_del == 404 and body_del.get("error_code") == "NOT_FOUND", (
                f"F21 ({mode}): Expected 404 NOT_FOUND on deleted/trashed session, got {(st_del, body_del)}"
            )
            assert zid_del not in env.arbiter.sessions, (
                f"F21 ({mode}): Deleted/trashed session remained resurrected in arbiter cache"
            )
            cold_sents = reopened.db.get_sentences_by_session(zid_del)
            if mode == "hard_delete":
                assert cold_sents == [], f"Orphaned sentences written for hard-deleted session: {cold_sents}"
            else:
                assert [s["sentence_destination"] for s in cold_sents] == ["Old one.", "Old two."], cold_sents


def test_save_admission_f21_f22_http_manual_retext_supersedes_progressive_sentence_stage(
    tmp_path: Path,
) -> None:
    """F21 HTTP RED: Manual Re-text advances progressive generation so delayed _run_sentence_stage cannot overwrite."""
    zid = "20261228164156"
    empty_rows = [
        ["0", "Haus", "Haus", "house", "1", "Haus eins.", "", "/haus/", "noun", "0"],
        ["0", "Baum", "Baum", "tree", "2", "Baum zwei.", "", "/baum/", "noun", "0"],
    ]
    prog_entered = threading.Event()
    prog_release = threading.Event()
    guard = threading.Lock()
    calls: list[str] = []

    def _prog_vs_manual(provider: str, text: str, _src: str, _tgt: str) -> str:
        with guard:
            calls.append(provider)
            idx = len(calls)
        if idx == 1:
            prog_entered.set()
            assert prog_release.wait(timeout=10.0), "Timed out releasing progressive sentence stage"
            return "\n".join(f"V1_PROG {provider}: {line}" for line in text.splitlines())
        return "\n".join(f"V2_MANUAL {provider}: {line}" for line in text.splitlines())

    with _reword_world(
        tmp_path,
        backend="sqlite",
        seed_default=False,
        failover_strategy="strict",
        text_chain="google",
    ) as env:
        env.config.set("triggers", "run_text_translation", "auto")
        env.config.set("triggers", "run_lemma_base_translation", "manual")
        env.config.set("triggers", "run_lemma_enrichment", "manual")
        env.trans_twin._translate_fn = _prog_vs_manual
        env.seed(zid, empty_rows, text="Haus eins.\nBaum zwei.", text_mode="multi")

        sse_ch = env.subscribe(zid)
        enq = env.arbiter.enqueue_progressive_translation(
            session_zid=zid,
            language="de",
            target_lang="ru",
            text_mode="multi",
            skip_intellifiller=True,
        )
        assert enq.get("status") in ("queued", "in_progress"), enq
        try:
            assert prog_entered.wait(timeout=5.0), "Progressive _run_sentence_stage never entered provider"
            with env.arbiter.enrichment_queue._lock:
                prog_fut = env.arbiter.enrichment_queue._active_progressive_sessions.get(zid)
            st_man, body_man = _post_json(
                env.port,
                "/session/retext",
                {"session_zid": zid, "language": "de", "text_mode": "multi", "retext_request_id": "manual:1"},
            )
            assert st_man == 200, (st_man, body_man)
            _drain(sse_ch)
        finally:
            prog_release.set()

        if prog_fut is not None:
            prog_fut.result(timeout=10.0)

        reopened = desk.SqliteStorageAdapter(
            config=env.config,
            resolved_paths=env.paths,
            db_path=Path(env.paths["sqlite_db_path"]),
            read_only=True,
        )
        cold_dests = [s["sentence_destination"] for s in reopened.db.get_sentences_by_session(zid)]
        assert cold_dests == ["V2_MANUAL google: Haus eins.", "V2_MANUAL google: Baum zwei."], (
            f"F21: Delayed progressive _run_sentence_stage overwrote manual Re-text: {cold_dests}"
        )
        st_stat, body_stat = _get_json(env.port, f"/session/status?zid={zid}&committed=1")
        assert st_stat == 200, body_stat
        assert [s["sentence_destination"] for s in body_stat["data"]["sentences"]] == cold_dests
        late_prog_evts = [
            ev for ev in _drain(sse_ch)
            if "V1_PROG" in str(ev.get("translatedText") or ev.get("translated_text") or ev.get("sentences") or "")
        ]
        assert late_prog_evts == [], f"Superseded progressive stage emitted V1_PROG SSE event: {late_prog_evts}"


def test_save_admission_f21_f22_http_separate_sessions_concurrent_control(tmp_path: Path) -> None:
    """F21 HTTP positive control: Independent sessions run Re-text concurrently without blocking or superseding."""
    from concurrent.futures import ThreadPoolExecutor

    zid_a = "20261228164157"
    zid_b = "20261228164158"
    rows_a = [
        ["0", "Haus", "Haus", "house", "1", "Alpha eins.", "OldA1.", "/h/", "n", "0"],
        ["0", "Baum", "Baum", "tree", "2", "Alpha zwei.", "OldA2.", "/b/", "n", "0"],
    ]
    rows_b = [
        ["0", "Kind", "Kind", "child", "1", "Beta eins.", "OldB1.", "/k/", "n", "0"],
        ["0", "Buch", "Buch", "book", "2", "Beta zwei.", "OldB2.", "/b/", "n", "0"],
    ]
    a_entered = threading.Event()
    a_release = threading.Event()

    def _session_gated(provider: str, text: str, _src: str, _tgt: str) -> str:
        if "Alpha" in text:
            a_entered.set()
            assert a_release.wait(timeout=10.0)
            return "\n".join(f"SESS_A {provider}: {line}" for line in text.splitlines())
        return "\n".join(f"SESS_B {provider}: {line}" for line in text.splitlines())

    with _reword_world(
        tmp_path,
        backend="sqlite",
        seed_default=False,
        failover_strategy="strict",
        text_chain="google",
    ) as env:
        env.trans_twin._translate_fn = _session_gated
        env.seed(zid_a, rows_a, text="Alpha eins.\nAlpha zwei.", text_mode="multi")
        env.seed(zid_b, rows_b, text="Beta eins.\nBeta zwei.", text_mode="multi")

        with ThreadPoolExecutor(max_workers=1) as pool:
            fut_a = pool.submit(
                _post_json,
                env.port,
                "/session/retext",
                {"session_zid": zid_a, "language": "de", "text_mode": "multi"},
            )
            try:
                assert a_entered.wait(timeout=5.0), "Session A Re-text did not enter provider"
                st_b, body_b = _post_json(
                    env.port,
                    "/session/retext",
                    {"session_zid": zid_b, "language": "de", "text_mode": "multi"},
                )
                assert st_b == 200, (st_b, body_b)
            finally:
                a_release.set()
            st_a, body_a = fut_a.result(timeout=10.0)
            assert st_a == 200, (st_a, body_a)

        reopened = desk.SqliteStorageAdapter(
            config=env.config,
            resolved_paths=env.paths,
            db_path=Path(env.paths["sqlite_db_path"]),
            read_only=True,
        )
        assert [s["sentence_destination"] for s in reopened.db.get_sentences_by_session(zid_a)] == [
            "SESS_A google: Alpha eins.",
            "SESS_A google: Alpha zwei.",
        ]
        assert [s["sentence_destination"] for s in reopened.db.get_sentences_by_session(zid_b)] == [
            "SESS_B google: Beta eins.",
            "SESS_B google: Beta zwei.",
        ]


def test_save_admission_f24_d14_http_retext_strict_offline_fallback_and_sentinel(
    tmp_path: Path, monkeypatch
) -> None:
    """F24 HTTP RED: strict/offline_fallback forbid secondary calls on 429; error sentinel never persists."""
    monkeypatch.setattr(desk, "is_network_online_multi", lambda *a, **kw: True)

    with _reword_world(
        tmp_path / "strict_and_off",
        backend="sqlite",
        seed_default=False,
        failover_strategy="strict",
        text_chain="google, deepl",
    ) as env:
        if not env.config.has_section("translation"):
            env.config.add_section("translation")
        env.config.set("translation", "translation_max_retries", "1")
        zid = "20261228164161"
        env.seed(zid, BASE_ROWS, text="Haus.\nBaum.", text_mode="multi")
        before = env.adapter.db.get_sentences_by_session(zid)

        # 1. strict WITH explicit text_reprocess_provider = google on Google 429
        env.config.set("pipeline", "failover_strategy", "strict")
        env.config.set("pipeline", "text_provider_chain", "google, deepl")
        env.config.set("pipeline", "text_reprocess_provider", "google")
        desk.clear_provider_cooldowns(config=env.config, resolved_paths=env.paths)
        env.trans_twin.provider_calls.clear()
        env.trans_twin.set_provider_mode("google", "429")
        st_s1, body_s1 = _post_json(
            env.port, "/session/retext", {"session_zid": zid, "language": "de", "text_mode": "multi"}
        )
        calls_s1 = [p for p, *_ in env.trans_twin.provider_calls]
        assert st_s1 >= 400 and set(calls_s1) == {"google"}, (st_s1, calls_s1, body_s1)
        assert env.adapter.db.get_sentences_by_session(zid) == before

        # 2. strict WITHOUT text_reprocess_provider on Google 429
        env.config.remove_option("pipeline", "text_reprocess_provider")
        desk.clear_provider_cooldowns(config=env.config, resolved_paths=env.paths)
        env.trans_twin.provider_calls.clear()
        st_s2, body_s2 = _post_json(
            env.port, "/session/retext", {"session_zid": zid, "language": "de", "text_mode": "multi"}
        )
        calls_s2 = [p for p, *_ in env.trans_twin.provider_calls]
        assert st_s2 >= 400 and set(calls_s2) == {"google"}, (st_s2, calls_s2, body_s2)
        assert env.adapter.db.get_sentences_by_session(zid) == before

        # 3. offline_fallback with online host probes on Google 429 (must NOT call deepl OR argos)
        env.config.set("pipeline", "failover_strategy", "offline_fallback")
        env.config.set("pipeline", "text_provider_chain", "google, deepl, argos")
        env.config.set("pipeline", "text_reprocess_provider", "google")
        env.config.set("pipeline", "fast_connectivity_check_ips", "8.8.8.8")
        desk.clear_provider_cooldowns(config=env.config, resolved_paths=env.paths)
        env.trans_twin.provider_calls.clear()
        st_off, body_off = _post_json(
            env.port, "/session/retext", {"session_zid": zid, "language": "de", "text_mode": "multi"}
        )
        calls_off = [p for p, *_ in env.trans_twin.provider_calls]
        assert st_off >= 400 and set(calls_off) == {"google"}, (st_off, calls_off, body_off)
        assert env.adapter.db.get_sentences_by_session(zid) == before
        env.trans_twin.set_provider_mode("google", "ok")

    # 4. Single-mode non-TranslationException producing [Translation Error: ...] sentinel MUST fail, never persist
    for backend in ("sqlite", "tsv"):
        with _reword_world(
            tmp_path / f"sentinel_{backend}",
            backend=backend,
            seed_default=False,
            failover_strategy="strict",
            text_chain="google",
        ) as env_s:
            zid_s = "20261228164162" if backend == "sqlite" else "20261228164163"
            single_row = [["0", "Haus", "Haus", "house", "1", "Das Haus.", "Old single.", "/h/", "n", "0"]]
            env_s.seed(zid_s, single_row, text="Das Haus.", text_mode="single")
            before_snap = env_s.snapshot()

            def _raise_generic(*_args, **_kwargs):
                raise RuntimeError("synthetic upstream socket breakdown")

            with monkeypatch.context() as mp:
                mp.setattr(desk, "translate_text", _raise_generic)
                st_sent, body_sent = _post_json(
                    env_s.port,
                    "/session/retext",
                    {"session_zid": zid_s, "language": "de", "text_mode": "single"},
                )
            assert st_sent >= 400 and body_sent.get("error_code") == "DESK_FAILED", (backend, st_sent, body_sent)
            assert env_s.snapshot() == before_snap, f"F24 ({backend}): Sentinel string persisted to storage"


def test_save_admission_f24_d14_http_chain_fallback_and_locked_preference_controls(tmp_path: Path) -> None:
    """F24/D14 HTTP controls: chain failover isolates lemma cooldown; repeated Re-text preserves preference (D14)."""
    with _reword_world(
        tmp_path,
        backend="sqlite",
        seed_default=False,
        failover_strategy="chain",
        text_chain="google, deepl, argos",
        lemma_chain="google, deepl",
    ) as env:
        if not env.config.has_section("translation"):
            env.config.add_section("translation")
        env.config.set("translation", "translation_max_retries", "1")
        zid = "20261228164164"
        env.seed(zid, BASE_ROWS, text="Haus.\nBaum.", text_mode="multi")

        # 1. Chain fallback on Google 429 stores DeepL + live:deepl provenance & keeps lemma cooldown isolated
        env.config.set("pipeline", "failover_strategy", "chain")
        env.config.set("pipeline", "text_reprocess_provider", "google")
        desk.clear_provider_cooldowns(config=env.config, resolved_paths=env.paths)
        env.trans_twin.provider_calls.clear()
        env.trans_twin.set_provider_mode("google", "429")
        st_ch, body_ch = _post_json(
            env.port, "/session/retext", {"session_zid": zid, "language": "de", "text_mode": "multi"}
        )
        assert st_ch == 200, (st_ch, body_ch)
        calls_ch = [p for p, *_ in env.trans_twin.provider_calls]
        assert calls_ch[0] == "google" and "deepl" in calls_ch, calls_ch
        sents_ch = env.adapter.db.get_sentences_by_session(zid)
        assert [s["sentence_destination"] for s in sents_ch] == ["deepl: Haus.", "deepl: Baum."], sents_ch
        assert [s["text_provenance"] for s in sents_ch] == ["live:deepl", "live:deepl"], sents_ch
        assert desk.is_provider_cooled_down(
            "google", config=env.config, resolved_paths=env.paths, task_type="lemma"
        ) is False

        # 2. Owner-locked D14: 3 consecutive successful manual Re-text calls preserve configured preference
        env.trans_twin.set_provider_mode("google", "ok")
        for has_pref in (True, False):
            desk.clear_provider_cooldowns(config=env.config, resolved_paths=env.paths)
            if has_pref:
                env.config.set("pipeline", "text_reprocess_provider", "google")
            elif env.config.has_option("pipeline", "text_reprocess_provider"):
                env.config.remove_option("pipeline", "text_reprocess_provider")
            env.trans_twin.provider_calls.clear()
            for idx in range(3):
                st_rep, body_rep = _post_json(
                    env.port,
                    "/session/retext",
                    {
                        "session_zid": zid,
                        "language": "de",
                        "text_mode": "multi",
                        "retext_request_id": f"d14-{int(has_pref)}:{idx}",
                    },
                )
                assert st_rep == 200, (has_pref, idx, st_rep, body_rep)
            called = [p for p, *_ in env.trans_twin.provider_calls]
            assert called == ["google", "google", "google"], (has_pref, called)
            assert [s["text_provenance"] for s in env.adapter.db.get_sentences_by_session(zid)] == [
                "live:google",
                "live:google",
            ]


def test_save_admission_2a_positions_overview_word_id_projection_and_pipelined_f14(tmp_path: Path) -> None:
    """Phase 2A edges: first/mid/last atomic rejection, Overview selection, word_id projection, pipelined F14+F16."""
    with _reword_world(tmp_path, backend="sqlite") as env:
        db_path = Path(env.paths["sqlite_db_path"])
        owner = "20261228201001"
        rows = [
            ["0", "Beim", "bei", "u", "1", "Beim Haus.", "U doma.", "", "", "1"],
            ["0", "Beim", "der", "etot", "1", "Beim Haus.", "U doma.", "", "", "0"],
            ["0", "Baum", "Baum", "derevo", "2", "Der Baum.", "Derevo.", "", "", "0"],
        ]
        _step724_http_seed_session(env, owner, rows)
        assert env.adapter.update_word_selection(
            owner, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="bei"
        ) is True
        words0, ov0, rcpts0 = _step724_http_cold_state(db_path, owner)
        id_bei, id_der, id_baum = words0[0]["id"], words0[1]["id"], words0[2]["id"]

        # 1. Invalid lemma/selection in FIRST, MIDDLE, and LAST positions aborts atomically with 0 mutation
        valid_a = {
            "row_id": 1, "word_id": id_der, "sentence_idx": 1, "token_order": 0,
            "target_lemma": "der", "column": "WordDestination", "value": "rollback-a",
        }
        valid_b = {
            "row_id": 2, "word_id": id_baum, "sentence_idx": 2, "token_order": 0,
            "target_lemma": "Baum", "column": "WordDestination", "value": "rollback-b",
        }
        bad_deltas = [
            {"row_id": 0, "word_id": id_bei, "sentence_idx": 1, "token_order": 0,
             "target_lemma": "bei", "column": "WordSource", "value": "   "},
            {"row_id": 0, "word_id": id_bei, "sentence_idx": 0, "target_sentence_idx": 1,
             "token_order": 0, "overview": True, "target_lemma": "bei",
             "column": "DeskSelected", "value": "oops"},
            {"row_id": 0, "word_id": id_bei, "sentence_idx": 1, "token_order": 0,
             "target_lemma": "bei", "column": "DeskSelected"},
        ]
        for bad_d in bad_deltas:
            for batch in ([bad_d, valid_a, valid_b], [valid_a, bad_d, valid_b], [valid_a, valid_b, bad_d]):
                st, pay = _post_json(env.port, "/session/save", {
                    "session_zid": owner, "language": "de", "deltas": batch,
                })
                assert st == 400 and pay.get("error_code") == "INVALID_PAYLOAD", (bad_d, st, pay)
                assert _step724_http_cold_state(db_path, owner) == (words0, ov0, rcpts0)

        # 2. NFC/NFD sibling collision rejected; short word & punctuation accepted on corrected Save
        st_nfc, _ = _post_json(env.port, "/session/save", {
            "session_zid": owner, "language": "de",
            "deltas": [
                {"row_id": 0, "word_id": id_bei, "sentence_idx": 1, "token_order": 0,
                 "target_lemma": "bei", "column": "WordSource", "value": "\u00fcber"},
                {"row_id": 1, "word_id": id_der, "sentence_idx": 1, "token_order": 0,
                 "target_lemma": "der", "column": "WordSource", "value": "u\u0308ber"},
            ],
        })
        assert st_nfc == 400
        assert _step724_http_cold_state(db_path, owner) == (words0, ov0, rcpts0)

        st_short, _ = _post_json(env.port, "/session/save", {
            "session_zid": owner, "language": "de",
            "deltas": [
                {"row_id": 0, "word_id": id_bei, "sentence_idx": 1, "token_order": 0,
                 "target_lemma": "bei", "column": "WordSource", "value": "a"},
                {"row_id": 2, "word_id": id_baum, "sentence_idx": 2, "token_order": 0,
                 "target_lemma": "Baum", "column": "WordSource", "value": "z.B."},
            ],
        })
        assert st_short == 200
        assert [w["lemma"] for w in _step724_http_cold_state(db_path, owner)[0]] == ["a", "der", "z.B."]

        # 3. Committed recovery projection carries authoritative SQLite word_id and client save seq
        st_rec, pay_rec = _get_json(env.port, f"/session/status?zid={owner}&committed=1&client_id=view-pipe")
        assert st_rec == 200, (st_rec, pay_rec)
        rec_data = pay_rec["data"]
        assert rec_data["client_last_save_seq"] == 0
        assert rec_data["client_in_flight_save_seqs"] == []
        projected_wids = [rec_data["rows"][str(i)]["word_id"] for i in range(3)]
        assert projected_wids == [id_bei, id_der, id_baum], projected_wids

        # 4. Pipelined F14 forward delivery (seq=1 then seq=2 sharing initial baseline 'etot') succeeds,
        #    while cross-view F16 conflict returns 409 ROW_STALE exposing current_value without mutating DB
        st_p1, _ = _post_json(env.port, "/session/save", {
            "session_zid": owner, "language": "de",
            "client_id": "view-pipe", "client_save_seq": 1,
            "deltas": [{
                "row_id": 1, "word_id": id_der, "sentence_idx": 1, "token_order": 0,
                "target_lemma": "der", "column": "WordDestination",
                "value": "orig-draft", "expected_value": "etot",
            }],
        })
        st_p2, _ = _post_json(env.port, "/session/save", {
            "session_zid": owner, "language": "de",
            "client_id": "view-pipe", "client_save_seq": 2,
            "deltas": [{
                "row_id": 1, "word_id": id_der, "sentence_idx": 1, "token_order": 0,
                "target_lemma": "der", "column": "WordDestination",
                "value": "newest-draft", "expected_value": "etot",
            }],
        })
        assert st_p1 == 200 and st_p2 == 200
        assert _step724_http_cold_state(db_path, owner)[0][1]["word_destination"] == "newest-draft"

        st_rec2, pay_rec2 = _get_json(env.port, f"/session/status?zid={owner}&committed=1&client_id=view-pipe")
        assert st_rec2 == 200 and pay_rec2["data"]["client_last_save_seq"] == 2

        st_f16, pay_f16 = _post_json(env.port, "/session/save", {
            "session_zid": owner, "language": "de",
            "client_id": "view-other", "client_save_seq": 1,
            "deltas": [{
                "row_id": 1, "word_id": id_der, "sentence_idx": 1, "token_order": 0,
                "target_lemma": "der", "column": "WordDestination",
                "value": "stale-other", "expected_value": "etot",
            }],
        })
        assert st_f16 == 409 and pay_f16.get("error_code") == "ROW_STALE", (st_f16, pay_f16)
        assert (pay_f16.get("details") or {}).get("current_value") == "newest-draft", pay_f16
        assert _step724_http_cold_state(db_path, owner)[0][1]["word_destination"] == "newest-draft"

        # 5. Invalid client_save_seq / expected_value types fail with 400 INVALID_PAYLOAD
        st_bseq, pay_bseq = _post_json(env.port, "/session/save", {
            "session_zid": owner, "language": "de", "client_save_seq": 1, "deltas": [],
        })
        assert st_bseq == 400 and pay_bseq.get("error_code") == "INVALID_PAYLOAD"
        st_bexp, pay_bexp = _post_json(env.port, "/session/save", {
            "session_zid": owner, "language": "de",
            "deltas": [{
                "row_id": 1, "word_id": id_der, "sentence_idx": 1, "token_order": 0,
                "target_lemma": "der", "column": "WordDestination",
                "value": "x", "expected_value": 123,
            }],
        })
        assert st_bexp == 400 and pay_bexp.get("error_code") == "INVALID_PAYLOAD"


def test_save_admission_4_4_http_f6_recovery_status_contract(tmp_path: Path) -> None:
    """Task 4.4 HTTP F6 recovery: uncommitted, in-flight, committed mixed batch, and concurrent divergence."""
    with _reword_world(tmp_path, backend="sqlite") as env:
        db_path = Path(env.paths["sqlite_db_path"])
        owner = "20261228204401"
        rows = [
            ["0", "Haus", "Haus", "dom", "1", "Das Haus.", "Dom.", "", "", "1"],
            ["0", "Baum", "Baum", "derevo", "2", "Der Baum.", "Derevo.", "", "", "0"],
        ]
        _step724_http_seed_session(env, owner, rows)
        words0, _, _ = _step724_http_cold_state(db_path, owner)
        id_haus = words0[0]["id"]
        cid = "kw-f6-client-a"

        # 1. Proven non-commit baseline before any write
        st0, p0 = _get_json(env.port, f"/session/status?zid={owner}&committed=1&client_id={cid}")
        assert st0 == 200 and p0["data"]["client_last_save_seq"] == 0
        assert p0["data"]["client_in_flight_save_seqs"] == []
        assert p0["data"]["rows"]["0"]["word_id"] == id_haus
        assert p0["data"]["rows"]["0"]["lemma"] == "Haus" and p0["data"]["rows"]["0"]["trans"] == "dom"

        # 2. In-flight save seq surfaces in client_in_flight_save_seqs while save_session holds gate
        import kardenwort_controller as ctrl_mod

        entered = threading.Event()
        release = threading.Event()
        orig_core = ctrl_mod.core_edit_save

        def _gated_core(*args: Any, **kwargs: Any) -> Any:
            entered.set()
            release.wait(10.0)
            return orig_core(*args, **kwargs)

        box: dict[str, Any] = {}

        def _do_mixed_save() -> None:
            box["res"] = _post_json(env.port, "/session/save", {
                "session_zid": owner, "language": "de",
                "client_id": cid, "client_save_seq": 1,
                "deltas": [
                    {"row_id": 0, "word_id": id_haus, "sentence_idx": 1, "token_order": 0,
                     "target_lemma": "Haus", "column": "WordSource", "value": "Heim", "expected_value": "Haus"},
                    {"row_id": 0, "word_id": id_haus, "sentence_idx": 1, "token_order": 0,
                     "target_lemma": "Haus", "column": "WordDestination", "value": "dom-2", "expected_value": "dom"},
                ],
            })

        ctrl_mod.core_edit_save = _gated_core
        t = threading.Thread(target=_do_mixed_save)
        try:
            t.start()
            assert entered.wait(5.0), "Mixed save did not enter core_edit_save"
            st_mid, p_mid = _get_json(env.port, f"/session/status?zid={owner}&committed=1&client_id={cid}")
            assert st_mid == 200
            assert 1 in p_mid["data"]["client_in_flight_save_seqs"], p_mid["data"]
            assert p_mid["data"]["client_last_save_seq"] == 0
        finally:
            release.set()
            t.join(timeout=10.0)
            ctrl_mod.core_edit_save = orig_core

        assert box["res"][0] == 200, box["res"]

        # 3. Settled mixed batch proves commit with updated word_id row values and empty in-flight set
        st_done, p_done = _get_json(env.port, f"/session/status?zid={owner}&committed=1&client_id={cid}")
        assert st_done == 200
        assert p_done["data"]["client_last_save_seq"] == 1
        assert p_done["data"]["client_in_flight_save_seqs"] == []
        assert p_done["data"]["rows"]["0"]["word_id"] == id_haus
        assert p_done["data"]["rows"]["0"]["lemma"] == "Heim"
        assert p_done["data"]["rows"]["0"]["trans"] == "dom-2"

        # 4. Concurrent divergence from another view surfaces durable Schloss while keeping cid seq=1
        st_other, _ = _post_json(env.port, "/session/save", {
            "session_zid": owner, "language": "de",
            "client_id": "kw-f6-client-b", "client_save_seq": 1,
            "deltas": [{
                "row_id": 0, "word_id": id_haus, "sentence_idx": 1, "token_order": 0,
                "target_lemma": "Heim", "column": "WordSource", "value": "Schloss", "expected_value": "Heim",
            }],
        })
        assert st_other == 200
        st_div, p_div = _get_json(env.port, f"/session/status?zid={owner}&committed=1&client_id={cid}")
        assert st_div == 200
        assert p_div["data"]["client_last_save_seq"] == 1
        assert p_div["data"]["rows"]["0"]["lemma"] == "Schloss"
