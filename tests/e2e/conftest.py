"""Shared real-HTTP, isolated-SQLite, Digital-Twin, and Chromium Playwright fixtures for canonical E2E suites."""
from __future__ import annotations

import configparser
from dataclasses import dataclass, field
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
import threading
import time
from typing import Any, Iterator
import urllib.parse

import pytest

from kardenwort_controller import ControllerRequestHandler, ProcessSupervisor, SessionArbiter, _controller_runtime
import kardenwort_desk as desk
from kardenwort_isolation import derive_protected_ports
from tests.browser_test_server import create_browser_test_server
from tests.fixtures.sidecar_twins import DigitalTwinSuite, FakeTtsCliAdapter, digital_twin_suite
from tests.live_asset_firewall import get_active_firewall_policy, load_live_config


ROOT_DIR = Path(__file__).resolve().parents[2]
E2E_TOKEN = "e2e-canonical-api-token"

STANDARD_HEADERS: list[str] = [
    "TokenOrder",
    "Quotation",
    "WordSourceInflectedForm",
    "WordSource",
    "WordDestination",
    "WordSourceIPA",
    "WordSourceMorphologyAI",
    "WordSourcePOS",
    "WordSourceGender",
    "SentenceSourceIndex",
    "SentenceSource",
    "SentenceDestination",
    "DeskSelected",
]

E2E_MAPPING_INI = (
    "[fields]\n"
    "TokenOrder\n"
    "Quotation\n"
    "WordSourceInflectedForm\n"
    "WordSource\n"
    "WordDestination\n"
    "WordSourceIPA\n"
    "WordSourceMorphologyAI\n"
    "WordSourcePOS\n"
    "WordSourceGender\n"
    "SentenceSourceIndex\n"
    "SentenceSource\n"
    "SentenceDestination\n"
    "DeskSelected\n\n"
    "[desk_columns]\n"
    "TokenOrder=token_order\n"
    "Quotation=quotation\n"
    "WordSourceInflectedForm=inflected\n"
    "WordSource=lemma\n"
    "WordDestination=word_translation\n"
    "WordSourceIPA=ipa\n"
    "WordSourceMorphologyAI=morphology\n"
    "WordSourcePOS=pos\n"
    "WordSourceGender=gender\n"
    "SentenceSourceIndex=sentence_index\n"
    "SentenceSource=sentence_source\n"
    "SentenceDestination=sentence_destination\n"
    "DeskSelected=selected\n\n"
    "[desk_editable]\n"
    "editable_columns=WordSourceInflectedForm,WordSource,WordDestination,DeskSelected\n"
)


def _derive_sentences_from_rows(
    zid: str,
    headers: list[str],
    rows: list[list[str]],
) -> list[dict[str, Any]]:
    idx_col = headers.index("SentenceSourceIndex") if "SentenceSourceIndex" in headers else -1
    src_col = headers.index("SentenceSource") if "SentenceSource" in headers else -1
    dst_col = headers.index("SentenceDestination") if "SentenceDestination" in headers else -1
    by_idx: dict[int, dict[str, Any]] = {}
    for row in rows:
        s_idx = int(row[idx_col]) if (idx_col != -1 and len(row) > idx_col and str(row[idx_col]).isdigit()) else 1
        if s_idx not in by_idx:
            src_val = row[src_col] if (src_col != -1 and len(row) > src_col) else ""
            dst_val = row[dst_col] if (dst_col != -1 and len(row) > dst_col) else ""
            by_idx[s_idx] = {
                "session_zid": zid,
                "sentence_index": s_idx,
                "sentence_source": src_val,
                "sentence_destination": dst_val,
                "sentence_destination2": dst_val,
            }
    return [by_idx[i] for i in sorted(by_idx)]


@dataclass
class E2EWorld:
    """Self-contained real-HTTP controller + real SQLite + Digital Twins + Chromium context helper."""

    base_url: str
    port: int
    token: str
    tmp_path: Path
    results_dir: Path
    favorites_dir: Path
    db_path: Path
    config_path: Path
    server: Any
    config: configparser.ConfigParser
    paths: dict[str, Any]
    adapter: desk.SqliteStorageAdapter
    twins: DigitalTwinSuite
    tts: FakeTtsCliAdapter
    browser: Any
    _extra_contexts: list[tuple[Any, list[str]]] = field(default_factory=list)
    last_teardown_seconds: float = 0.0

    def seed_session(
        self,
        zid: str,
        text: str,
        rows: list[list[str]],
        sentences: list[dict[str, Any]] | None = None,
        *,
        headers: list[str] | None = None,
        language: str = "de",
        target_language: str = "ru",
        text_mode: str = "multi",
        slug: str | None = None,
        row_provenances: dict[int, str] | None = None,
        text_provenance: str = "google",
    ) -> str:
        eff_headers = list(headers or STANDARD_HEADERS)
        copied_rows = [list(r) for r in rows]
        eff_sentences = (
            [dict(s) for s in sentences]
            if sentences is not None
            else _derive_sentences_from_rows(zid, eff_headers, copied_rows)
        )
        eff_slug = slug or f"sess-{zid}"
        working_tsv = self.results_dir / f"{zid}-{eff_slug}.{language}.tsv"
        self.adapter.save_session(
            session_zid=zid,
            slug=eff_slug,
            source_language=language,
            target_language=target_language,
            text_mode=text_mode,
            source_raw_text=text,
            headers=eff_headers,
            data_rows=copied_rows,
            comments=[],
            working_tsv_path=working_tsv,
            row_provenances=row_provenances,
            text_provenance=text_provenance,
            sentences=eff_sentences,
        )
        return zid

    def seed_two_sentence_session(
        self,
        zid: str = "20261215060001",
        *,
        language: str = "de",
        target_language: str = "ru",
        text_mode: str = "multi",
        repeated_lemma: bool = False,
        empty_translations: bool = False,
    ) -> str:
        if repeated_lemma:
            text = "Das Haus ist neu.\nDas Haus ist alt."
            s1_dst = "" if empty_translations else "Дом новый."
            s2_dst = "" if empty_translations else "Дом старый."
            w1_dst = "" if empty_translations else "дом"
            w2_dst = "" if empty_translations else "здание"
            rows = [
                [
                    "0", "Haus", "Haus", "Haus", w1_dst, "/haʊs/", "Noun|Sg",
                    "n.", "n", "1", "Das Haus ist neu.", s1_dst, "0",
                ],
                [
                    "0", "Haus", "Haus", "Haus", w2_dst, "/haʊs/", "Noun|Sg",
                    "n.", "n", "2", "Das Haus ist alt.", s2_dst, "0",
                ],
            ]
            sentences = [
                {
                    "session_zid": zid,
                    "sentence_index": 1,
                    "sentence_source": "Das Haus ist neu.",
                    "sentence_destination": s1_dst,
                    "sentence_destination2": s1_dst,
                },
                {
                    "session_zid": zid,
                    "sentence_index": 2,
                    "sentence_source": "Das Haus ist alt.",
                    "sentence_destination": s2_dst,
                    "sentence_destination2": s2_dst,
                },
            ]
        else:
            text = "Das Haus ist gross.\nDer Baum ist alt."
            s1_dst = "" if empty_translations else "Дом большой."
            s2_dst = "" if empty_translations else "Дерево старое."
            w1_dst = "" if empty_translations else "дом"
            w2_dst = "" if empty_translations else "дерево"
            rows = [
                [
                    "0", "Haus", "Haus", "Haus", w1_dst, "/haʊs/", "Noun|Sg",
                    "n.", "n", "1", "Das Haus ist gross.", s1_dst, "0",
                ],
                [
                    "0", "Baum", "Baum", "Baum", w2_dst, "/baʊm/", "Noun|Sg",
                    "n.", "m", "2", "Der Baum ist alt.", s2_dst, "0",
                ],
            ]
            sentences = [
                {
                    "session_zid": zid,
                    "sentence_index": 1,
                    "sentence_source": "Das Haus ist gross.",
                    "sentence_destination": s1_dst,
                    "sentence_destination2": s1_dst,
                },
                {
                    "session_zid": zid,
                    "sentence_index": 2,
                    "sentence_source": "Der Baum ist alt.",
                    "sentence_destination": s2_dst,
                    "sentence_destination2": s2_dst,
                },
            ]
        provs = None if empty_translations else {0: "google", 1: "google"}
        return self.seed_session(
            zid,
            text,
            rows,
            sentences=sentences,
            language=language,
            target_language=target_language,
            text_mode=text_mode,
            row_provenances=provs,
            text_provenance="" if empty_translations else "google",
        )

    def desk_url(
        self,
        zid: str,
        *,
        seq_num: int | None = None,
        theme: str | None = None,
        extra_qs: dict[str, str] | None = None,
    ) -> str:
        params: dict[str, str] = {"zid": zid}
        if seq_num is not None:
            params["seq_num"] = str(seq_num)
        if theme is not None:
            params["theme"] = theme
        if extra_qs:
            params.update(extra_qs)
        return f"{self.base_url}/session/render?{urllib.parse.urlencode(params)}"

    def dict_url(self, zid: str, *, theme: str = "compact") -> str:
        params = urllib.parse.urlencode({"zid": zid, "view": "goldendict", "theme": theme})
        return f"{self.base_url}/lookup?{params}"

    def admin_url(self) -> str:
        return f"{self.base_url}/admin"

    def api_request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        token: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        eff_token = self.token if token is None else token
        req_headers = dict(headers or {})
        if eff_token:
            req_headers.setdefault("X-API-Token", eff_token)
        raw_body: bytes | None = None
        if body is not None:
            raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        conn = HTTPConnection("127.0.0.1", self.port, timeout=10.0)
        try:
            conn.request(method, path, body=raw_body, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"_raw": raw}
            return resp.status, parsed
        finally:
            conn.close()

    def open_desk(
        self,
        page: Any,
        zid: str,
        *,
        seq_num: int | None = None,
        theme: str | None = None,
        wait_sse: bool = False,
    ) -> Any:
        page.goto(self.desk_url(zid, seq_num=seq_num, theme=theme), wait_until="domcontentloaded")
        page.wait_for_function("() => window.__stateReady !== undefined")
        page.evaluate("() => window.__stateReady")
        page.get_by_test_id("kw-source-container").wait_for(state="visible")
        if wait_sse:
            page.evaluate(
                "args => { if (window.SSEBridge && (!window.SSEBridge.getActiveZid "
                "|| !window.SSEBridge.getActiveZid())) "
                "window.SSEBridge.connect(args.zid, args.url, args.token); }",
                {"zid": zid, "url": self.base_url, "token": self.token},
            )
            page.wait_for_function(
                "() => { const el = document.querySelector('[data-testid=\"kw-sse-status\"]'); "
                "return !!el && el.getAttribute('data-sync') === 'synced'; }"
            )
        return page

    def reload_desk(self, page: Any, *, wait_sse: bool = False, zid: str | None = None) -> Any:
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("() => window.__stateReady !== undefined")
        page.evaluate("() => window.__stateReady")
        page.get_by_test_id("kw-source-container").wait_for(state="visible")
        if wait_sse and zid:
            page.evaluate(
                "args => { if (window.SSEBridge && (!window.SSEBridge.getActiveZid "
                "|| !window.SSEBridge.getActiveZid())) "
                "window.SSEBridge.connect(args.zid, args.url, args.token); }",
                {"zid": zid, "url": self.base_url, "token": self.token},
            )
            page.wait_for_function(
                "() => { const el = document.querySelector('[data-testid=\"kw-sse-status\"]'); "
                "return !!el && el.getAttribute('data-sync') === 'synced'; }"
            )
        return page

    def flush_state(self, page: Any) -> None:
        page.evaluate("() => (window.flushPendingSave ? window.flushPendingSave() : Promise.resolve())")

    def get_words(self, zid: str) -> list[dict[str, Any]]:
        return self.adapter.db.get_words_by_session(zid)

    def get_sentences(self, zid: str) -> list[dict[str, Any]]:
        return self.adapter.db.get_sentences_by_session(zid)

    def open_window(self, *, authenticated: bool = True) -> tuple[Any, Any, list[str]]:
        ctx_kwargs: dict[str, Any] = {"viewport": {"width": 1280, "height": 800}}
        if authenticated:
            ctx_kwargs["extra_http_headers"] = {"X-API-Token": self.token}
        context = self.browser.new_context(**ctx_kwargs)
        page = context.new_page()
        page.set_default_timeout(8000)
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        self._extra_contexts.append((context, errors))
        return context, page, errors

    def close_extra_windows(self) -> None:
        captured_errors: list[str] = []
        while self._extra_contexts:
            context, errors = self._extra_contexts.pop()
            try:
                context.close()
            finally:
                captured_errors.extend(errors)
        assert captured_errors == [], f"Unexpected pageerror in extra window(s): {captured_errors}"


def _build_e2e_config(
    tmp_path: Path,
    results_dir: Path,
    favorites_dir: Path,
    db_path: Path,
    mapping_path: Path,
    deepl_settings_path: Path,
    twins: DigitalTwinSuite,
    tts: FakeTtsCliAdapter,
) -> tuple[configparser.ConfigParser, dict[str, Any], dict[str, Any], Path]:
    config, paths, goldendict, _ = desk.load_config(ROOT_DIR / "config.ini")
    if config.has_section("environment"):
        for key in list(config["environment"].keys()):
            if key in paths:
                config.set("environment", key, str(paths[key]))
    config.set("environment", "deepl_settings_file", str(deepl_settings_path))
    config.set("environment", "kardenwort_workspace", str(tmp_path))
    config.read_dict(
        {
            "storage": {
                "backend": "sqlite",
                "sqlite_db_path": str(db_path),
                "cache_ttl_seconds": "0",
            },
            "project_structure": {
                "generated_results_dir": str(results_dir),
            },
            "settings": {
                "default_language": "de",
                "default_target_language": "ru",
                "anki_mapping_file": str(mapping_path),
                "favorites_output_dir": str(favorites_dir),
                "favorites_prefix": "",
                "save_to_favorites_on_export": "true",
                "send_to_anki_after_export": "false",
                "export_selection_mode": "selected",
            },
            "sentences_mode": {
                "enabled": "true",
                "delivery_mode": "container",
                "spawn_order": "reverse",
                "tab_bar_position": "top",
                "parent_mode": "full",
                "sentence_deduplicate_pos_aware": "true",
                "overview_deduplicate_pos_aware": "false",
            },
            "rendering": {
                "display_mode": "monolithic",
                "filter_selected_only": "false",
                "highlight_same_lemma": "false",
                "hover_highlight": "true",
                "hover_highlight_rainbow": "true",
                "hover_highlight_bookmarks": "3",
            },
            "pipeline": {
                "progressive_text_translation": "false",
                "text_provider_chain": "google, deepl, argos",
                "lemma_provider_chain": "google, deepl, argos",
                "text_base_provider": "google",
                "lemma_base_provider": "google",
                "text_reprocess_provider": "google",
                "lemma_reprocess_provider": "google",
                "failover_strategy": "chain",
                "fast_connectivity_check_ips": "",
                "provider_call_timeout": "5.0",
            },
            "triggers": {
                "run_text_translation": "manual",
                "run_lemma_base_translation": "manual",
                "run_lemma_enrichment": "manual",
            },
            "languages": {
                "de_prompt": "de_default",
                "en_prompt": "en_default",
            },
            "audio": {
                "playback_engine": "anki_tts_cli",
                "lmb_play": "false",
                "lmb_source": "lemma",
                "rmb_play": "false",
                "rmb_source": "inflection",
            },
            "server": {
                "enabled": "true",
                "host": "127.0.0.1",
                "api_key": E2E_TOKEN,
                "update_delivery": "controller",
            },
            "wordfill": {"enabled": "false"},
            "classification": {"enabled": "false"},
            "timeouts": {
                "translation_timeout": "5",
                "intellifiller_timeout": "5",
            },
        }
    )
    twins.apply_to_config(config)
    config_path = tmp_path / "config.ini"
    with config_path.open("w", encoding="utf-8") as handle:
        config.write(handle)

    paths.update(
        base_dir=tmp_path,
        kardenwort_workspace=tmp_path,
        results_dir=results_dir,
        generated_results_dir=results_dir,
        favorites_output_dir=favorites_dir,
        sqlite_db_path=db_path,
        storage_backend="sqlite",
        anki_mapping_file=mapping_path,
        anki_tts_cli=tts.script_path,
        kardenwort_python=Path(sys.executable),
    )
    goldendict = dict(goldendict)
    goldendict.update(
        run_intellifiller=False,
        server_enabled=True,
        server_host="127.0.0.1",
        server_api_key=E2E_TOKEN,
    )
    return config, paths, goldendict, config_path


@pytest.fixture
def e2e_world(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    browser: Any,
    owned_browser_lifetime: Any,
) -> Iterator[E2EWorld]:
    """Real isolated SQLite + ControllerServer + Digital Twins with bounded teardown."""
    monkeypatch.delenv("KARDENWORT_NATIVE_REPO", raising=False)
    results_dir = tmp_path / "results"
    favorites_dir = tmp_path / "favorites"
    results_dir.mkdir(parents=True, exist_ok=True)
    favorites_dir.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "e2e.db"
    mapping_path = tmp_path / "anki-mapping.ini"
    mapping_path.write_text(E2E_MAPPING_INI, encoding="utf-8")
    deepl_settings = tmp_path / "deepl-settings.ini"
    deepl_secrets = tmp_path / "deepl-secrets.ini"
    deepl_settings.write_text("[Security]\nSecretsPath=deepl-secrets.ini\n", encoding="utf-8")
    deepl_secrets.write_text("[DeepL]\nKey=e2e-fixture-deepl-key\n", encoding="utf-8")
    tts = FakeTtsCliAdapter.create(tmp_path)

    active_policy = get_active_firewall_policy()
    protected_ports = (
        active_policy.protected_ports
        if active_policy is not None
        else derive_protected_ports(load_live_config(ROOT_DIR))
    )

    with digital_twin_suite(
        translation_kwargs={"semicolon_split": True},
        protected_ports=protected_ports,
    ) as twins:
        config, paths, goldendict, config_path = _build_e2e_config(
            tmp_path,
            results_dir,
            favorites_dir,
            db_path,
            mapping_path,
            deepl_settings,
            twins,
            tts,
        )
        with _controller_runtime(
            create_browser_test_server(ControllerRequestHandler, excluded_ports=protected_ports)
        ) as server:
            port = server.server_port
            config.set("server", "port", str(port))
            config.set("server", "controller_port", str(port))
            goldendict["server_port"] = port
            server.config = config
            server.resolved_paths = paths
            server.goldendict = goldendict
            server.api_key = E2E_TOKEN
            server.seq_counter = 0
            server.seq_lock = threading.Lock()
            server.start_time = time.time()
            arbiter = SessionArbiter(config, paths, wordfill_cfg={"enabled": False})
            arbiter.goldendict = goldendict
            server.arbiter = arbiter
            server.supervisor = ProcessSupervisor(config, paths, enabled=False)
            adapter = desk.SqliteStorageAdapter(config, paths)
            arbiter.storage_adapter = adapter
            server.start()

            world = E2EWorld(
                base_url=f"http://127.0.0.1:{port}",
                port=port,
                token=E2E_TOKEN,
                tmp_path=tmp_path,
                results_dir=results_dir,
                favorites_dir=favorites_dir,
                db_path=db_path,
                config_path=config_path,
                server=server,
                config=config,
                paths=paths,
                adapter=adapter,
                twins=twins,
                tts=tts,
                browser=browser,
            )
            try:
                yield world
            finally:
                t0 = time.perf_counter()
                try:
                    world.close_extra_windows()
                finally:
                    owned_browser_lifetime.close()
                world.last_teardown_seconds = time.perf_counter() - t0


@pytest.fixture
def e2e_page(e2e_world: E2EWorld, browser: Any, owned_browser_lifetime: Any) -> Iterator[Any]:
    """Fresh isolated authenticated Chromium page with automatic pageerror enforcement."""
    _ = owned_browser_lifetime
    context = browser.new_context(
        viewport={"width": 1280, "height": 800},
        extra_http_headers={"X-API-Token": e2e_world.token},
    )
    page = context.new_page()
    page.set_default_timeout(8000)
    errors: list[str] = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    try:
        yield page
    finally:
        context.close()
        assert errors == [], f"Unexpected browser pageerror(s): {errors}"


@pytest.fixture
def e2e_unauth_page(e2e_world: E2EWorld, browser: Any, owned_browser_lifetime: Any) -> Iterator[Any]:
    """Fresh isolated unauthenticated Chromium page (zero X-API-Token header) for fail-closed auth tests."""
    _ = (e2e_world, owned_browser_lifetime)
    context = browser.new_context(viewport={"width": 1280, "height": 800})
    page = context.new_page()
    page.set_default_timeout(8000)
    errors: list[str] = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    try:
        yield page
    finally:
        context.close()
        assert errors == [], f"Unexpected browser pageerror(s): {errors}"
