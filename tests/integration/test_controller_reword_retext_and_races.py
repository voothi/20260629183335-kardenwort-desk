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
import socket
import threading
import time
from typing import Any, Iterator
import urllib.error
import urllib.request

import pytest

from kardenwort_controller import ControllerRequestHandler, ProcessSupervisor, SessionArbiter, _controller_runtime
from kardenwort_controller_lifetime import ControllerHTTPServer
import kardenwort_delivery as delivery
import kardenwort_desk as desk
from kardenwort_desk import ErrorCode, StructuredError
import kardenwort_events as events
from kardenwort_save_receipts import SaveReceipt
from kardenwort_state_runtime import refresh_preferences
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
