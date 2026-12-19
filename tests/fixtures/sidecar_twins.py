"""Deterministic in-process loopback HTTP Digital Twins for sidecars and CLI adapters.

Implements the exact wire contracts for:
- :8081 SpaCy tokenization (`GET /health`, `POST /tokenize`)
- :8082 Translation (`GET /health`, `POST /translate` with toggleable 429/quota/timeout)
- :8083 IntelliFiller enrichment (`GET /health`, `POST /enrich` and `/api/v1/*`)
- :8765 AnkiConnect JSON-RPC (`GET /`, `POST /`)
- `anki-tts-cli` fake subprocess adapter (`FakeTtsCliAdapter`)

Each HTTP twin binds its own ephemeral `127.0.0.1:<port>` so endpoint circuit-breaker
state keyed by `server_url` stays strictly isolated across services.
"""
from __future__ import annotations

from collections import deque
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler
import io
import json
from pathlib import Path
import socket
import threading
from typing import Any, Callable, Iterable, Iterator
import wave

from tests.browser_test_server import create_browser_test_server
import text_tokenizer as tok


@dataclass(frozen=True)
class TwinResponse:
    """Normalized HTTP response returned by a twin dispatch handler."""

    status: int
    payload: Any = None
    content_type: str = "application/json"
    raw_bytes: bytes | None = None


@dataclass(frozen=True)
class ProviderFault:
    """Declarative fault configuration for a translation provider."""

    mode: str = "ok"
    delay_seconds: float = 0.5
    status_code: int | None = None
    error_code: str | None = None
    message: str | None = None


def _encode_twin_response(response: TwinResponse) -> tuple[int, str, bytes]:
    if response.raw_bytes is not None:
        return response.status, response.content_type, response.raw_bytes
    body = json.dumps(response.payload, ensure_ascii=False).encode("utf-8")
    return response.status, response.content_type, body


class _TwinRequestHandler(BaseHTTPRequestHandler):
    """Low-latency loopback JSON handler with zero reverse-DNS lookups."""

    protocol_version = "HTTP/1.0"

    def setup(self) -> None:
        super().setup()
        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.connection.settimeout(5.0)

    def address_string(self) -> str:
        return self.client_address[0]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def _write_response(self, response: TwinResponse) -> None:
        status, content_type, body = _encode_twin_response(response)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_request(self, method: str, body: dict[str, Any] | None) -> None:
        response = self.server.twin_dispatch(method, self.path, body)
        self._write_response(response)

    def do_GET(self) -> None:
        self._handle_request("GET", None)

    def do_POST(self) -> None:
        try:
            body = self._read_json_body()
        except (ValueError, UnicodeDecodeError):
            self._write_response(TwinResponse(400, {"status": "error", "message": "Invalid JSON body"}))
            return
        self._handle_request("POST", body)


class _LoopbackTwinBase:
    """Shared lifecycle owner for one isolated ephemeral loopback HTTP twin."""

    def __init__(self, *, port: int = 0, excluded_ports: Iterable[int] = ()) -> None:
        self.lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self.release_event = threading.Event()
        self._server = create_browser_test_server(
            _TwinRequestHandler,
            port=port,
            excluded_ports=excluded_ports,
        )
        self._server.twin_dispatch = self._dispatch
        self._started = False

    @property
    def port(self) -> int:
        return self._server.server_port

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        if not self._started:
            self._server.start()
            self._started = True

    def close(self) -> None:
        self.release_event.set()
        self._server.server_close()
        self._started = False

    def _record_request(self, payload: dict[str, Any]) -> None:
        with self.lock:
            self.requests.append(dict(payload))

    def _dispatch(self, method: str, path: str, body: dict[str, Any] | None) -> TwinResponse:
        raise NotImplementedError


def _default_spacy_tokens(text: str, language: str) -> list[dict[str, Any]]:
    _ = language
    words = tok.build_word_list(text)
    tokens: list[dict[str, Any]] = []
    cursor = 0
    for word in words:
        found = text.find(word, cursor)
        idx = found if found >= 0 else cursor
        cursor = idx + len(word)
        tokens.append(
            {
                "word": word,
                "lemma": tok.utf8_to_lower(word),
                "pos": "NOUN",
                "gender": "",
                "tag": "NN",
                "morphology": "",
                "sentence_index": 1,
                "idx": idx,
                "whitespace": " ",
            }
        )
    return tokens


class SpacyTwin(_LoopbackTwinBase):
    """Loopback Digital Twin implementing the :8081 SpaCy `/tokenize` wire contract."""

    def __init__(
        self,
        *,
        tokenize_fn: Callable[[str, str], list[dict[str, Any]]] | None = None,
        port: int = 0,
        excluded_ports: Iterable[int] = (),
    ) -> None:
        super().__init__(port=port, excluded_ports=excluded_ports)
        self._tokenize_fn = tokenize_fn or _default_spacy_tokens
        self._mode = "ok"
        self._delay_seconds = 0.5
        self._error_message = "SpaCy twin error"

    def set_mode(self, mode: str, *, delay_seconds: float = 0.5, message: str = "SpaCy twin error") -> None:
        with self.lock:
            self._mode = mode
            self._delay_seconds = delay_seconds
            self._error_message = message

    def _current_mode(self) -> tuple[str, float, str]:
        with self.lock:
            return self._mode, self._delay_seconds, self._error_message

    def _handle_tokenize(self, body: dict[str, Any]) -> TwinResponse:
        self._record_request(body)
        mode, delay, message = self._current_mode()
        if mode == "timeout":
            self.release_event.wait(delay)
            return TwinResponse(
                504,
                {
                    "status": "error",
                    "error_code": "TOKENIZE_TIMEOUT",
                    "code": "ERR_TIMEOUT",
                    "message": message,
                    "zid": body.get("zid"),
                    "trace_id": body.get("trace_id"),
                },
            )
        if mode == "error":
            return TwinResponse(
                503,
                {
                    "status": "error",
                    "error_code": "TOKENIZE_FAILED",
                    "code": "ERR_SPACY_FAILED",
                    "message": message,
                    "zid": body.get("zid"),
                    "trace_id": body.get("trace_id"),
                },
            )
        text = str(body.get("text") or "")
        language = str(body.get("language") or "de")
        tokens = self._tokenize_fn(text, language)
        return TwinResponse(
            200,
            {
                "status": "success",
                "zid": body.get("zid"),
                "trace_id": body.get("trace_id"),
                "tokens": tokens,
                "duration_ms": 0.5,
            },
        )

    def _dispatch(self, method: str, path: str, body: dict[str, Any] | None) -> TwinResponse:
        if method == "GET" and path in ("/health", "/api/v1/health", "/"):
            return TwinResponse(
                200,
                {
                    "status": "success",
                    "service": "kardenwort-spacy-server",
                    "loaded_models": ["de", "en"],
                    "models": {
                        "de": {"model_name": "de_core_news_sm", "idle_seconds": 0.0, "simplemma_warmed": True},
                        "en": {"model_name": "en_core_web_sm", "idle_seconds": 0.0, "simplemma_warmed": True},
                    },
                    "model_idle_ttl_seconds": 0,
                    "uptime_seconds": 1.0,
                },
            )
        if method == "POST" and path in ("/tokenize", "/api/v1/tokenize"):
            return self._handle_tokenize(body or {})
        return TwinResponse(404, {"status": "error", "error_code": "NOT_FOUND", "message": "Not found"})


def _default_translate_line(provider: str, line: str, semicolon_split: bool) -> str:
    if semicolon_split and "; " in line:
        return "; ".join(f"{provider}: {part}" for part in line.split("; "))
    return f"{provider}: {line}"


def _default_translate(provider: str, text: str, semicolon_split: bool) -> str:
    if provider == "mock":
        return f"[MOCK] {text}"
    return "\n".join(_default_translate_line(provider, line, semicolon_split) for line in text.splitlines())


def _rate_limit_code(provider: str, custom_code: str | None) -> str:
    if custom_code:
        return custom_code
    return "ERR_GOOGLE_RATE_LIMIT" if provider == "google" else "ERR_RATE_LIMIT"


def _quota_code(provider: str, custom_code: str | None) -> str:
    if custom_code:
        return custom_code
    return "ERR_DEEPL_QUOTA" if provider == "deepl" else "ERR_QUOTA_EXCEEDED"


def _translation_error_response(
    status: int,
    code: str,
    message: str,
    provider: str,
    body: dict[str, Any],
    *,
    retryable: bool,
) -> TwinResponse:
    return TwinResponse(
        status,
        {
            "status": "error",
            "code": code,
            "message": message,
            "provider": provider,
            "retryable": retryable,
            "details": {"http_code": status},
            "zid": body.get("zid"),
            "trace_id": body.get("trace_id"),
        },
    )


_VALID_TRANSLATION_PROVIDERS = frozenset({"google", "deepl", "argos", "mock"})


def _resolve_twin_provider_chain(body: dict[str, Any]) -> list[str]:
    raw_chain = body.get("chain")
    if isinstance(raw_chain, list):
        items = [str(p).strip().lower() for p in raw_chain if str(p).strip()]
    elif isinstance(raw_chain, str) and raw_chain.strip():
        items = [p.strip().lower() for p in raw_chain.split(",") if p.strip()]
    else:
        raw_prov = str(body.get("provider") or "google").strip().lower()
        items = [p.strip().lower() for p in raw_prov.split(",") if p.strip()]
    providers = items or ["google"]
    strategy = str(body.get("strategy") or body.get("failover_strategy") or "").strip().lower()
    auto_failover = bool(body.get("auto_failover"))
    if strategy == "strict" and not auto_failover:
        return [providers[0]]
    if len(providers) == 1 and auto_failover:
        if providers[0] == "google":
            extra = ["deepl", "argos"] if body.get("deepl_api_key") else ["argos"]
            return [providers[0], *extra]
        if providers[0] == "deepl":
            return ["deepl", "google", "argos"]
    return providers


class TranslationTwin(_LoopbackTwinBase):
    """Loopback Digital Twin implementing the :8082 `/translate` wire contract."""

    def __init__(
        self,
        *,
        translate_fn: Callable[[str, str, str, str], str] | None = None,
        semicolon_split: bool = False,
        require_deepl_key: bool = False,
        port: int = 0,
        excluded_ports: Iterable[int] = (),
    ) -> None:
        super().__init__(port=port, excluded_ports=excluded_ports)
        self._translate_fn = translate_fn
        self._semicolon_split = semicolon_split
        self._require_deepl_key = require_deepl_key
        self.provider_calls: list[tuple[str, str, str, str]] = []
        self._provider_faults: dict[str, ProviderFault] = {}
        self._queued_faults: dict[str, deque[ProviderFault]] = {}

    def set_provider_mode(
        self,
        provider: str,
        mode: str = "ok",
        *,
        delay_seconds: float = 0.5,
        status_code: int | None = None,
        error_code: str | None = None,
        message: str | None = None,
    ) -> None:
        fault = ProviderFault(
            mode=mode,
            delay_seconds=delay_seconds,
            status_code=status_code,
            error_code=error_code,
            message=message,
        )
        with self.lock:
            self._provider_faults[provider] = fault

    def queue_provider_mode(self, provider: str, *modes: str | ProviderFault) -> None:
        items = [item if isinstance(item, ProviderFault) else ProviderFault(mode=item) for item in modes]
        with self.lock:
            self._queued_faults.setdefault(provider, deque()).extend(items)

    def _next_fault(self, provider: str) -> ProviderFault:
        with self.lock:
            queued = self._queued_faults.get(provider)
            if queued:
                return queued.popleft()
            return self._provider_faults.get(provider, ProviderFault())

    def _build_fault_response(self, fault: ProviderFault, provider: str, body: dict[str, Any]) -> TwinResponse | None:
        mode = fault.mode
        if mode in ("429", "rate_limit"):
            return _translation_error_response(
                fault.status_code or 429,
                _rate_limit_code(provider, fault.error_code),
                fault.message or "HTTP 429 Too Many Requests",
                provider,
                body,
                retryable=True,
            )
        if mode == "quota":
            return _translation_error_response(
                fault.status_code or 456,
                _quota_code(provider, fault.error_code),
                fault.message or "Quota exceeded",
                provider,
                body,
                retryable=False,
            )
        if mode == "timeout":
            self.release_event.wait(fault.delay_seconds)
            return _translation_error_response(
                fault.status_code or 504,
                fault.error_code or "ERR_TIMEOUT",
                fault.message or "Provider request timed out",
                provider,
                body,
                retryable=True,
            )
        if mode in ("unavailable", "503"):
            return _translation_error_response(
                fault.status_code or 503,
                fault.error_code or "ERR_NETWORK_UNREACHABLE",
                fault.message or "Provider unavailable",
                provider,
                body,
                retryable=True,
            )
        return None

    def _translate_text(self, provider: str, text: str, source: str, target: str) -> str:
        if self._translate_fn is not None:
            return self._translate_fn(provider, text, source, target)
        return _default_translate(provider, text, self._semicolon_split)

    def _handle_translate(self, body: dict[str, Any]) -> TwinResponse:
        providers = _resolve_twin_provider_chain(body)
        requested = providers[0]
        text = str(body.get("text") or "")
        source = str(body.get("source") or "de")
        target = str(body.get("target") or "ru")
        deepl_key = str(body.get("deepl_api_key") or "").strip()
        with self.lock:
            self.requests.append(dict(body))
        for p in providers:
            if p not in _VALID_TRANSLATION_PROVIDERS:
                return _translation_error_response(
                    400,
                    "ERR_UNSUPPORTED_PROVIDER",
                    f"Unsupported translation provider: '{p}'",
                    p,
                    body,
                    retryable=False,
                )
        last_fault: TwinResponse | None = None
        for current in providers:
            with self.lock:
                self.provider_calls.append((current, text, source, target))
            if current == "deepl" and self._require_deepl_key and not deepl_key:
                return _translation_error_response(
                    401,
                    "ERR_DEEPL_AUTH",
                    "Missing DeepL API key",
                    current,
                    body,
                    retryable=False,
                )
            fault = self._next_fault(current)
            fault_response = self._build_fault_response(fault, current, body)
            if fault_response is not None:
                last_fault = fault_response
                continue
            translated = self._translate_text(current, text, source, target)
            is_fallback = current != requested
            payload: dict[str, Any] = {
                "status": "success",
                "translated_text": translated,
                "provider": current,
                "provider_requested": requested,
                "provider_resolved": current,
                "resolved_provider": current,
                "is_fallback": is_fallback,
                "cached": False,
                "zid": body.get("zid"),
                "trace_id": body.get("trace_id"),
                "duration_ms": 0.5,
            }
            if is_fallback:
                payload["failover_from"] = requested
                payload["failed_over"] = True
            return TwinResponse(200, payload)
        assert last_fault is not None
        return last_fault

    def _dispatch(self, method: str, path: str, body: dict[str, Any] | None) -> TwinResponse:
        if method == "GET" and path == "/health":
            return TwinResponse(200, {"status": "ok", "providers": {"google": "ok", "deepl": "ok", "argos": "warm"}})
        if method == "POST" and path == "/translate":
            return self._handle_translate(body or {})
        return TwinResponse(404, {"status": "error", "message": "Not found"})


def _default_enrich_rows(rows: list[dict[str, Any]], payload: dict[str, Any]) -> list[dict[str, Any]]:
    _ = payload
    enriched: list[dict[str, Any]] = []
    for row in rows:
        word = str(row.get("WordSource") or row.get("word") or "")
        enriched.append(
            {
                "row_id": row.get("row_id", 0),
                "WordDestination": f"trans_{word}",
                "WordSourceIPA": f"/ipa_{word}/",
                "WordSourceMorphologyAI": "Noun|Sing",
            }
        )
    return enriched


class IntelliFillerTwin(_LoopbackTwinBase):
    """Loopback Digital Twin implementing the :8083 `/enrich` wire contract."""

    def __init__(
        self,
        *,
        enrich_fn: Callable[[list[dict[str, Any]], dict[str, Any]], list[dict[str, Any]]] | None = None,
        gated: bool = False,
        port: int = 0,
        excluded_ports: Iterable[int] = (),
    ) -> None:
        super().__init__(port=port, excluded_ports=excluded_ports)
        self._enrich_fn = enrich_fn or _default_enrich_rows
        self._mode = "ok"
        self._delay_seconds = 0.5
        self._error_message = "IntelliFiller twin rejected request"
        self.gate_event = threading.Event()
        if not gated:
            self.gate_event.set()
        self.on_request_event = threading.Event()

    def set_mode(
        self,
        mode: str = "ok",
        *,
        delay_seconds: float = 0.5,
        message: str = "IntelliFiller twin rejected request",
    ) -> None:
        with self.lock:
            self._mode = mode
            self._delay_seconds = delay_seconds
            self._error_message = message

    def close(self) -> None:
        self.gate_event.set()
        super().close()

    def _current_mode(self) -> tuple[str, float, str]:
        with self.lock:
            return self._mode, self._delay_seconds, self._error_message

    def _build_fault_response(
        self,
        mode: str,
        delay: float,
        message: str,
        trace_id: str,
        zid: str = "",
    ) -> TwinResponse | None:
        if mode in ("429", "rate_limit"):
            return TwinResponse(
                429,
                {
                    "status": "error",
                    "zid": zid,
                    "trace_id": trace_id,
                    "code": "ERR_LLM_RATE_LIMIT",
                    "message": "Rate limit exceeded (429)",
                    "row_id": 0,
                    "retryable": True,
                    "details": {"http_code": 429},
                },
            )
        if mode == "timeout":
            self.release_event.wait(delay)
            return TwinResponse(
                504,
                {
                    "status": "error",
                    "zid": zid,
                    "trace_id": trace_id,
                    "code": "ERR_LLM_TIMEOUT",
                    "message": "IntelliFiller request timed out",
                    "row_id": 0,
                    "retryable": True,
                    "details": {"http_code": 504},
                },
            )
        if mode == "auth":
            return TwinResponse(
                401,
                {
                    "status": "error",
                    "zid": zid,
                    "trace_id": trace_id,
                    "code": "ERR_LLM_AUTH",
                    "message": message,
                    "row_id": 0,
                    "retryable": False,
                    "details": {"http_code": 401},
                },
            )
        if mode == "network":
            return TwinResponse(
                503,
                {
                    "status": "error",
                    "zid": zid,
                    "trace_id": trace_id,
                    "code": "ERR_LLM_NETWORK",
                    "message": message,
                    "row_id": 0,
                    "retryable": True,
                    "details": {"http_code": 503},
                },
            )
        if mode == "parse":
            return TwinResponse(
                422,
                {
                    "status": "error",
                    "zid": zid,
                    "trace_id": trace_id,
                    "code": "ERR_LLM_PARSE",
                    "message": message,
                    "row_id": 0,
                    "retryable": False,
                    "details": {"http_code": 422},
                },
            )
        if mode == "malformed":
            return TwinResponse(200, content_type="application/json", raw_bytes=b"{not-valid-json")
        if mode in ("error", "provider_rejected"):
            return TwinResponse(
                502,
                {
                    "status": "error",
                    "zid": zid,
                    "trace_id": trace_id,
                    "code": "ERR_LLM_FAILED",
                    "message": message,
                    "row_id": 0,
                    "retryable": False,
                    "details": {"http_code": 502},
                },
            )
        return None

    def _handle_enrich(self, body: dict[str, Any]) -> TwinResponse:
        self._record_request(body)
        self.on_request_event.set()
        self.gate_event.wait(5.0)
        mode, delay, message = self._current_mode()
        trace_id = str(body.get("trace_id") or "")
        zid = str(body.get("zid") or "")
        fault = self._build_fault_response(mode, delay, message, trace_id, zid=zid)
        if fault is not None:
            return fault
        rows = list(body.get("rows") or [])
        enriched = self._enrich_fn(rows, body)
        if mode == "truncated" and len(enriched) > 1:
            enriched = enriched[: max(1, len(enriched) // 2)]
        return TwinResponse(
            200,
            {
                "status": "success",
                "zid": zid,
                "trace_id": trace_id,
                "enriched_rows": enriched,
                "duration_ms": 0.5,
            },
        )

    def _dispatch(self, method: str, path: str, body: dict[str, Any] | None) -> TwinResponse:
        if method == "GET" and path in ("/health", "/api/v1/health"):
            return TwinResponse(
                200,
                {
                    "status": "ok",
                    "backend": "digital_twin",
                    "model": "twin-model",
                    "prompts": ["morphology_and_ipa", "de_default", "en_default"],
                    "uptime_seconds": 1.0,
                    "server_time": "2026-12-16T00:00:00",
                    "zid": "20261216000000",
                },
            )
        if method == "POST" and path in ("/enrich", "/api/v1/enrich"):
            return self._handle_enrich(body or {})
        return TwinResponse(404, {"status": "error", "message": "Not found"})


class AnkiConnectTwin(_LoopbackTwinBase):
    """Loopback Digital Twin implementing the :8765 AnkiConnect JSON-RPC contract."""

    def __init__(
        self,
        *,
        decks: list[str] | None = None,
        models: list[str] | None = None,
        port: int = 0,
        excluded_ports: Iterable[int] = (),
    ) -> None:
        super().__init__(port=port, excluded_ports=excluded_ports)
        self.decks: set[str] = set(decks or ["Default"])
        self.models: set[str] = set(models or ["Basic 20240218092126"])
        self.notes: dict[int, dict[str, Any]] = {}
        self._next_id = 1000
        self._failed_actions: dict[str, str] = {}
        self._actions: dict[str, Callable[[dict[str, Any]], Any]] = {
            "version": self._act_version,
            "deckNames": self._act_deck_names,
            "modelNames": self._act_model_names,
            "createDeck": self._act_create_deck,
            "addNote": self._act_add_note,
            "addNotes": self._act_add_notes,
            "findNotes": self._act_find_notes,
        }

    def fail_action(self, action: str, error_message: str | None) -> None:
        with self.lock:
            if error_message is None:
                self._failed_actions.pop(action, None)
            else:
                self._failed_actions[action] = error_message

    def _alloc_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _act_version(self, params: dict[str, Any]) -> int:
        _ = params
        return 6

    def _act_deck_names(self, params: dict[str, Any]) -> list[str]:
        _ = params
        return sorted(self.decks)

    def _act_model_names(self, params: dict[str, Any]) -> list[str]:
        _ = params
        return sorted(self.models)

    def _act_create_deck(self, params: dict[str, Any]) -> int:
        deck = str(params.get("deck") or "").strip()
        if deck:
            self.decks.add(deck)
        return self._alloc_id()

    def _act_add_note(self, params: dict[str, Any]) -> int:
        note = dict(params.get("note") or {})
        note_id = self._alloc_id()
        self.notes[note_id] = note
        return note_id

    def _act_add_notes(self, params: dict[str, Any]) -> list[int]:
        return [self._act_add_note({"note": note}) for note in (params.get("notes") or [])]

    def _act_find_notes(self, params: dict[str, Any]) -> list[int]:
        query = str(params.get("query") or "").strip().lower()
        if not query:
            return sorted(self.notes)
        return [
            note_id
            for note_id, note in sorted(self.notes.items())
            if query in json.dumps(note, ensure_ascii=False).lower()
        ]

    def _handle_rpc(self, body: dict[str, Any]) -> TwinResponse:
        self._record_request(body)
        action = str(body.get("action") or "")
        params = dict(body.get("params") or {})
        with self.lock:
            failure = self._failed_actions.get(action)
            if failure is not None:
                return TwinResponse(200, {"result": None, "error": failure})
            handler = self._actions.get(action)
            if handler is None:
                return TwinResponse(200, {"result": None, "error": f"unsupported action: {action}"})
            return TwinResponse(200, {"result": handler(params), "error": None})

    def _dispatch(self, method: str, path: str, body: dict[str, Any] | None) -> TwinResponse:
        if method == "GET" and path == "/":
            return TwinResponse(200, content_type="text/plain", raw_bytes=b"AnkiConnect v.6")
        if method == "POST" and path == "/":
            return self._handle_rpc(body or {})
        return TwinResponse(404, {"result": None, "error": "Not found"})


def pcm_wav_bytes(frames: int = 800) -> bytes:
    """Return a valid minimal 1-channel 16-bit 8kHz RIFF/PCM WAV payload."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as media:
        media.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        media.writeframes(b"\x00\x00" * frames)
    return buffer.getvalue()


_FAKE_TTS_CLI_TEMPLATE = '''"""Deterministic fake anki-tts-cli subprocess adapter for canonical tests."""
import json
import os
from pathlib import Path
import socket
import sys
import threading
import wave

DEFAULT_MODE = __DEFAULT_MODE__
STDERR_MESSAGE = __STDERR_MESSAGE__
LOG_FILE = __LOG_FILE__
SILENCE_MP3 = __SILENCE_MP3__
TEXT_MODES = __TEXT_MODES__


def _parse_args(argv):
    stateless = False
    no_play = False
    output = None
    i = 0
    positional = []
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            positional.extend(argv[i + 1:])
            break
        if arg == "--stateless":
            stateless = True
        elif arg == "--no-play":
            no_play = True
        elif arg == "--output" and i + 1 < len(argv):
            i += 1
            output = argv[i]
        else:
            positional.append(arg)
        i += 1
    text = positional[0] if len(positional) > 0 else ""
    lang = positional[1] if len(positional) > 1 else ""
    return stateless, no_play, output, text, lang


def _write_wav(destination):
    with wave.open(destination, "wb") as media:
        media.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        media.writeframes(b"\\x00\\x00" * 800)


def _record_call(argv, stateless, no_play, output, text, lang):
    if not LOG_FILE:
        return
    entry = {
        "argv": argv,
        "stateless": stateless,
        "no_play": no_play,
        "output": output,
        "text": text,
        "lang": lang,
    }
    with open(LOG_FILE, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\\n")


def _signal_hang():
    port = os.environ.get("TWIN_TTS_SIGNAL_PORT", "").strip()
    if port.isdigit():
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.sendto(str(os.getpid()).encode("ascii"), ("127.0.0.1", int(port)))
    threading.Event().wait()


def _emit_output(mode, output):
    if not output:
        return 0
    dest = Path(output)
    if mode == "mp3" and SILENCE_MP3:
        dest.write_bytes(Path(SILENCE_MP3).read_bytes())
        return 0
    if mode == "oversize":
        dest.write_bytes(b"x" * (8 * 1024 * 1024 + 1))
        return 0
    if mode == "invalid":
        dest.write_bytes(b"not-audio")
        return 0
    _write_wav(str(dest))
    return 0


def main():
    argv = sys.argv[1:]
    stateless, no_play, output, text, lang = _parse_args(argv)
    _record_call(argv, stateless, no_play, output, text, lang)
    mode = TEXT_MODES.get(text, DEFAULT_MODE)
    if mode == "hang":
        _signal_hang()
    if mode == "fail":
        sys.stderr.write(STDERR_MESSAGE + "\\n")
        return 1
    return _emit_output(mode, output)


if __name__ == "__main__":
    raise SystemExit(main())
'''


_DEFAULT_TTS_TEXT_MODES: dict[str, str] = {
    "hang": "hang",
    "failure": "fail",
    "oversize": "oversize",
    "invalid": "invalid",
    "mpeg": "mp3",
}


@dataclass(frozen=True)
class FakeTtsCliAdapter:
    """Self-contained fake `anki-tts-cli.py` script with structured JSONL call recording."""

    script_path: Path
    log_path: Path | None = None

    @classmethod
    def create(
        cls,
        tmp_path: Path,
        *,
        mode: str = "wav",
        stderr_message: str = "fake tts error",
        log_file: Path | None = None,
        silence_mp3: Path | None = None,
        text_modes: dict[str, str] | None = None,
    ) -> FakeTtsCliAdapter:
        script_path = Path(tmp_path) / "fake_anki_tts_cli.py"
        resolved_log = Path(log_file) if log_file is not None else Path(tmp_path) / "fake_tts_calls.jsonl"
        default_mp3 = Path(__file__).resolve().parent / "silence.mp3"
        resolved_mp3 = silence_mp3 if silence_mp3 is not None else (default_mp3 if default_mp3.is_file() else None)
        merged_modes = dict(_DEFAULT_TTS_TEXT_MODES)
        if text_modes:
            merged_modes.update(text_modes)
        source = (
            _FAKE_TTS_CLI_TEMPLATE.replace("__DEFAULT_MODE__", repr(mode))
            .replace("__STDERR_MESSAGE__", repr(stderr_message))
            .replace("__LOG_FILE__", repr(str(resolved_log)))
            .replace("__SILENCE_MP3__", repr(str(resolved_mp3) if resolved_mp3 else ""))
            .replace("__TEXT_MODES__", repr(merged_modes))
        )
        script_path.write_text(source, encoding="utf-8")
        return cls(script_path=script_path, log_path=resolved_log)

    def read_calls(self) -> list[dict[str, Any]]:
        if self.log_path is None or not self.log_path.is_file():
            return []
        lines = [line for line in self.log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [json.loads(line) for line in lines]


@dataclass
class DigitalTwinSuite:
    """Unified handle for all four isolated loopback HTTP sidecar twins."""

    spacy: SpacyTwin
    translation: TranslationTwin
    intellifiller: IntelliFillerTwin
    ankiconnect: AnkiConnectTwin
    _extra: dict[str, Any] = field(default_factory=dict)

    @property
    def spacy_url(self) -> str:
        return self.spacy.url

    @property
    def translation_url(self) -> str:
        return self.translation.url

    @property
    def intellifiller_url(self) -> str:
        return self.intellifiller.url

    @property
    def ankiconnect_url(self) -> str:
        return self.ankiconnect.url

    def apply_to_config(self, config: Any) -> None:
        if not config.has_section("services"):
            config.add_section("services")
        config.set("services", "spacy_server_url", self.spacy_url)
        config.set("services", "translation_server_url", self.translation_url)
        config.set("services", "intellifiller_server_url", self.intellifiller_url)
        config.set("services", "anki_connect_url", self.ankiconnect_url)


@contextmanager
def spacy_twin(**kwargs: Any) -> Iterator[SpacyTwin]:
    twin = SpacyTwin(**kwargs)
    twin.start()
    try:
        yield twin
    finally:
        twin.close()


@contextmanager
def translation_twin(**kwargs: Any) -> Iterator[TranslationTwin]:
    twin = TranslationTwin(**kwargs)
    twin.start()
    try:
        yield twin
    finally:
        twin.close()


@contextmanager
def intellifiller_twin(**kwargs: Any) -> Iterator[IntelliFillerTwin]:
    twin = IntelliFillerTwin(**kwargs)
    twin.start()
    try:
        yield twin
    finally:
        twin.close()


@contextmanager
def ankiconnect_twin(**kwargs: Any) -> Iterator[AnkiConnectTwin]:
    twin = AnkiConnectTwin(**kwargs)
    twin.start()
    try:
        yield twin
    finally:
        twin.close()


def _resolve_twin_port(base: dict[str, Any] | None, cfg_port: int) -> int:
    if base is not None and "port" in base and base["port"] is not None:
        return int(base["port"])
    return int(cfg_port or 0)


def _validate_distinct_twin_ports(ports: dict[str, int]) -> None:
    seen: dict[int, str] = {}
    for name, port in ports.items():
        if port == 0:
            continue
        if port in seen:
            raise ValueError(f"Twin {name} port {port} collides with twin {seen[port]} port {port}")
        seen[port] = name


def _merge_twin_port_kwargs(
    base: dict[str, Any] | None,
    port: int,
    excluded_ports: tuple[int, ...],
) -> dict[str, Any]:
    merged = dict(base or {})
    if merged.get("port") is None:
        merged.pop("port", None)
    if port:
        merged.setdefault("port", port)
    if excluded_ports:
        existing = tuple(merged.get("excluded_ports") or ())
        merged["excluded_ports"] = existing + excluded_ports
    return merged


def _plan_suite_twin_kwargs(
    specs: tuple[tuple[str, dict[str, Any] | None, int], ...],
    protected_ports: Iterable[int],
) -> dict[str, dict[str, Any]]:
    base_excluded = tuple(protected_ports)
    ports = {name: _resolve_twin_port(base, cfg_port) for name, base, cfg_port in specs}
    _validate_distinct_twin_ports(ports)
    planned: dict[str, dict[str, Any]] = {}
    for name, base, cfg_port in specs:
        sibling_explicit = tuple(p for other, p in ports.items() if other != name and p != 0)
        planned[name] = _merge_twin_port_kwargs(base, cfg_port, base_excluded + sibling_explicit)
    return planned


def _with_bound_exclusions(kwargs: dict[str, Any], bound_ports: list[int]) -> dict[str, Any]:
    if not bound_ports:
        return kwargs
    merged = dict(kwargs)
    existing = tuple(merged.get("excluded_ports") or ())
    merged["excluded_ports"] = existing + tuple(bound_ports)
    return merged


@contextmanager
def digital_twin_suite(
    *,
    spacy_kwargs: dict[str, Any] | None = None,
    translation_kwargs: dict[str, Any] | None = None,
    intellifiller_kwargs: dict[str, Any] | None = None,
    ankiconnect_kwargs: dict[str, Any] | None = None,
    testing_cfg: Any = None,
    protected_ports: Iterable[int] = (),
) -> Iterator[DigitalTwinSuite]:
    specs = (
        ("spacy", spacy_kwargs, int(getattr(testing_cfg, "spacy_twin_port", 0) or 0)),
        ("translation", translation_kwargs, int(getattr(testing_cfg, "translation_twin_port", 0) or 0)),
        ("intellifiller", intellifiller_kwargs, int(getattr(testing_cfg, "intellifiller_twin_port", 0) or 0)),
        ("ankiconnect", ankiconnect_kwargs, int(getattr(testing_cfg, "anki_connect_twin_port", 0) or 0)),
    )
    planned = _plan_suite_twin_kwargs(specs, protected_ports)
    bound_ports: list[int] = []
    with ExitStack() as stack:
        spacy = stack.enter_context(spacy_twin(**_with_bound_exclusions(planned["spacy"], bound_ports)))
        bound_ports.append(spacy.port)
        translation = stack.enter_context(
            translation_twin(**_with_bound_exclusions(planned["translation"], bound_ports))
        )
        bound_ports.append(translation.port)
        intellifiller = stack.enter_context(
            intellifiller_twin(**_with_bound_exclusions(planned["intellifiller"], bound_ports))
        )
        bound_ports.append(intellifiller.port)
        ankiconnect = stack.enter_context(
            ankiconnect_twin(**_with_bound_exclusions(planned["ankiconnect"], bound_ports))
        )
        yield DigitalTwinSuite(
            spacy=spacy,
            translation=translation,
            intellifiller=intellifiller,
            ankiconnect=ankiconnect,
        )
