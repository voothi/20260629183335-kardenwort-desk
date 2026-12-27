"""Canonical integration suite for real SSE fan-out, progressive workers, and audio/TTS runtime.

Covers UC-02 and UC-10 over real loopback HTTP SSE, real progressive worker subprocesses,
real `kardenwort_audio_runtime` + `FakeTtsCliAdapter`, and `anki-tts-cli.py` hardening contracts
with zero DB mocks and zero sleeps.
"""
from __future__ import annotations

from contextlib import contextmanager
import configparser
import errno
import http.client
from http.server import BaseHTTPRequestHandler
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable, Iterator
import urllib.parse

import pytest

from kardenwort_audio import AudioError
import kardenwort_audio_runtime as audio_rt
import kardenwort_controller as controller
from kardenwort_controller import (
    ControllerRequestHandler,
    ProcessSupervisor,
    SessionArbiter,
    SidecarService,
    WindowsJobObject,
    _controller_runtime,
)
from kardenwort_controller_lifetime import ControllerHTTPServer, stop_owned_process
import kardenwort_desk as desk
import kardenwort_events as events
from kardenwort_events import EventDispatcher
from kardenwort_progressive_context import decode_runtime, encode_runtime
from kardenwort_state_runtime import refresh_preferences
from scripts import audit_progressive_worker as worker_audit
from tests.browser_test_server import create_browser_test_server
from tests.fixtures.sidecar_twins import FakeTtsCliAdapter


ROOT_DIR = Path(__file__).resolve().parents[2]
CLI_PATH = ROOT_DIR.parent / "20260119103526-anki-tts-cli" / "anki-tts-cli.py"
SILENCE_MP3_PATH = ROOT_DIR / "tests" / "fixtures" / "silence.mp3"
TOKEN = "phase3-sse-audio-token"
SESSION_ZID = "20261214150001"


def _wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0, interval: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout
    waiter = threading.Event()
    while time.monotonic() < deadline:
        if predicate():
            return True
        waiter.wait(interval)
    return bool(predicate())


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong(0)
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == 259  # STILL_ACTIVE
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _post_json(
    host: str,
    port: int,
    path: str,
    body: dict[str, Any],
    *,
    token: str = TOKEN,
) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection(host, port, timeout=5.0)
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


@contextmanager
def _sse_controller(tmp_path: Path) -> Iterator[tuple[str, Any, Any]]:
    config, paths, gd, _ = desk.load_config(ROOT_DIR / "config.ini")
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "sse.db"
    config.read_dict(
        {
            "storage": {"backend": "sqlite", "sqlite_db_path": str(db_path)},
            "project_structure": {"generated_results_dir": str(results_dir)},
            "server": {"api_key": TOKEN, "update_delivery": "controller"},
            "wordfill": {"enabled": "false"},
        }
    )
    paths = dict(paths)
    paths.update(
        base_dir=tmp_path,
        results_dir=results_dir,
        generated_results_dir=results_dir,
        sqlite_db_path=db_path,
        storage_backend="sqlite",
    )
    # Standard ControllerRequestHandler preserves HTTP/1.1 streaming for SSE
    with _controller_runtime(create_browser_test_server(ControllerRequestHandler)) as server:
        config.set("server", "port", str(server.server_port))
        config.set("server", "controller_port", str(server.server_port))
        server.config = config
        server.resolved_paths = paths
        server.goldendict = dict(gd, server_api_key=TOKEN, server_port=server.server_port)
        server.api_key = TOKEN
        server.seq_counter = 0
        server.seq_lock = threading.Lock()
        server.start_time = time.time()
        server.arbiter = SessionArbiter(config, paths, wordfill_cfg={"enabled": False})
        server.arbiter.goldendict = server.goldendict
        server.supervisor = ProcessSupervisor(config, paths, enabled=False)
        server.wordfill = {"enabled": False}
        adapter = desk.SqliteStorageAdapter(config=config, resolved_paths=paths, db_path=db_path)
        refresh_preferences(config, paths)
        server.ui_cfg = desk.resolve_ui_config(config)
        server.start()
        yield f"http://127.0.0.1:{server.server_port}", server, adapter


# =============================================================================
# 1. Real SSE EventDispatcher Fan-Out, Gap Delivery & Clean Bounded Teardown
# =============================================================================

def test_event_dispatcher_multiplex_global_overflow_and_superseded_close():
    dispatcher = EventDispatcher()

    # Multiplex registration, dedup, targeted publish, dynamic update, unregister
    q_mux = dispatcher.register_stream("stream-1", ["Z1", "Z2", "Z1"])
    assert dispatcher.has_subscribers("Z1") is True
    assert dispatcher.has_subscribers("Z2") is True
    assert dispatcher.has_subscribers("Z3") is False

    dispatcher.publish("Z1", {"stage": "enrichment", "marker": "m1"})
    dispatcher.publish("Z2", {"stage": "translated_text", "marker": "m2"})
    assert q_mux.get_nowait()["marker"] == "m1"
    assert q_mux.get_nowait()["marker"] == "m2"

    assert dispatcher.update_stream_sessions("stream-1", ["Z2", "Z3"]) is True
    assert dispatcher.has_subscribers("Z1") is False
    assert dispatcher.has_subscribers("Z3") is True
    dispatcher.publish("Z1", {"marker": "ignored"})
    assert q_mux.empty()
    dispatcher.publish("Z3", {"marker": "m3"})
    assert q_mux.get_nowait()["marker"] == "m3"

    # publish_global delivers once to 0-session, emptied, multi-session, and single-session queues
    q_zero = dispatcher.register_stream("stream-zero", [])
    q_emptied = dispatcher.register_stream("stream-emptied", ["Z9"])
    assert dispatcher.update_stream_sessions("stream-emptied", []) is True
    q_single = dispatcher.register("Z4")

    dispatcher.publish_global({"type": "preferences_updated", "preferences": {"values": {"theme": "light"}}})
    for q_target in (q_mux, q_zero, q_emptied, q_single):
        assert q_target.qsize() == 1
        assert q_target.get_nowait()["type"] == "preferences_updated"

    # Queue overflow (>1000) emits resync_required gap marker (scope="stream" vs session_zid)
    q_ov_mux = dispatcher.register_stream("stream-ov", ["ZA", "ZB"])
    q_ov_single = dispatcher.register("ZC")
    for idx in range(1005):
        dispatcher.publish("ZA" if idx % 2 == 0 else "ZB", {"seq": idx})
        dispatcher.publish("ZC", {"seq": idx})
    assert q_ov_mux.qsize() == 1
    assert q_ov_single.qsize() == 1
    ov_mux_ev = q_ov_mux.get_nowait()
    assert ov_mux_ev["type"] == "resync_required" and ov_mux_ev.get("scope") == "stream"
    assert q_ov_single.get_nowait() == {"type": "resync_required", "session_zid": "ZC"}

    # Re-registering same stream_id delivers STREAM_CLOSED sentinel even after overflow
    for idx in range(1005):
        dispatcher.publish("ZA", {"seq": idx})
    new_q = dispatcher.register_stream("stream-ov", ["ZA"])
    assert new_q is not q_ov_mux
    assert q_ov_mux.get_nowait() is events.STREAM_CLOSED

    # Clean unregister teardown
    dispatcher.unregister_stream("stream-1", q_mux)
    dispatcher.unregister_stream("stream-zero", q_zero)
    dispatcher.unregister_stream("stream-emptied", q_emptied)
    dispatcher.unregister_stream("stream-ov", new_q)
    dispatcher.unregister("Z4", q_single)
    dispatcher.unregister("ZC", q_ov_single)
    assert dispatcher.update_stream_sessions("stream-1", ["Z2"]) is False


def test_http_sse_subscriptions_live_delivery_and_superseded_reconnect_teardown(tmp_path: Path):
    with _sse_controller(tmp_path) as (url, server, _):
        parsed = urllib.parse.urlsplit(url)
        host, port = str(parsed.hostname), int(parsed.port or 80)
        dispatcher = EventDispatcher.get_instance()

        # Negative validation controls on /api/v1/events/subscriptions
        st_unauth, _ = _post_json(
            host, port, "/api/v1/events/subscriptions", {"stream_id": "s1", "sessions": ["Z1"]}, token="bad"
        )
        assert st_unauth == 403

        conn_method = http.client.HTTPConnection(host, port, timeout=5.0)
        try:
            conn_method.request("GET", "/api/v1/events/subscriptions", headers={"X-API-Token": TOKEN})
            assert conn_method.getresponse().status == 405
        finally:
            conn_method.close()

        st_bad, _ = _post_json(host, port, "/api/v1/events/subscriptions", {"stream_id": "bad id!", "sessions": ["Z1"]})
        assert st_bad == 400
        st_many, _ = _post_json(
            host,
            port,
            "/api/v1/events/subscriptions",
            {"stream_id": "s-many", "sessions": [f"Z{i}" for i in range(257)]},
        )
        assert st_many == 400
        st_missing, _ = _post_json(
            host, port, "/api/v1/events/subscriptions", {"stream_id": "no-such-stream", "sessions": ["Z1"]}
        )
        assert st_missing == 404

        # Live SSE stream + dynamic subscription update + superseded reconnect teardown
        stream_id = "canonical-sse-stream-1"
        s_a, s_b, s_c = "20261214150101", "20261214150102", "20261214150103"
        conn1 = http.client.HTTPConnection(host, port, timeout=5.0)
        conn2 = http.client.HTTPConnection(host, port, timeout=5.0)
        eof_event = threading.Event()
        remainder: list[bytes] = []
        try:
            path = f"/api/v1/events?session={s_a}&stream_id={stream_id}&sessions={s_a},{s_b}"
            conn1.request("GET", path, headers={"X-API-Token": TOKEN, "Accept": "text/event-stream"})
            resp1 = conn1.getresponse()
            assert resp1.status == 200
            line1 = resp1.fp.readline().decode("utf-8").strip()
            assert line1.startswith("data:")
            connected = json.loads(line1[5:].strip())
            assert connected["type"] == "connected"
            assert connected["stream_id"] == stream_id
            assert connected["sessions"] == [s_a, s_b]
            resp1.fp.readline()  # blank delimiter

            # Dynamically update sessions: drop s_a, keep s_b, add s_c
            st_upd, _ = _post_json(
                host,
                port,
                "/api/v1/events/subscriptions",
                {"stream_id": stream_id, "sessions": [s_b, s_c]},
            )
            assert st_upd == 200
            assert not dispatcher.has_subscribers(s_a)
            assert dispatcher.has_subscribers(s_c)

            # Publish on dropped s_a (ignored) then added s_c (delivered)
            dispatcher.publish(s_a, {"marker": "dropped"})
            dispatcher.publish(s_c, {"marker": "delivered-c"})
            ev_line = resp1.fp.readline().decode("utf-8").strip()
            assert ev_line.startswith("data:")
            ev_payload = json.loads(ev_line[5:].strip())
            assert ev_payload["session_zid"] == s_c and ev_payload["marker"] == "delivered-c"
            resp1.fp.readline()

            # Drain first stream in thread, then reconnect with identical stream_id -> prompt EOF
            def _drain_first() -> None:
                try:
                    remainder.append(resp1.read())
                finally:
                    eof_event.set()

            reader = threading.Thread(target=_drain_first, daemon=True)
            reader.start()

            conn2.request("GET", path, headers={"X-API-Token": TOKEN, "Accept": "text/event-stream"})
            resp2 = conn2.getresponse()
            assert resp2.status == 200
            second_connected = resp2.fp.readline().decode("utf-8")
            assert '"type": "connected"' in second_connected

            assert eof_event.wait(timeout=2.0), "Superseded SSE stream loop did not close promptly"
            assert b": ping" not in b"".join(remainder)
        finally:
            conn1.close()
            conn2.close()


# =============================================================================
# 2. Progressive Worker Storage Ownership & Runtime-Stdin Admission
# =============================================================================

def _make_worker_runtime(owner: Path, *, backend: str) -> tuple[configparser.ConfigParser, dict[str, Any], Path]:
    owner.mkdir(parents=True, exist_ok=True)
    mapping = owner / "anki-mapping.ini"
    mapping.write_text(
        "[fields]\nWordSource\nSentenceSource\nSentenceDestination\nSentenceSourceIndex\n\n"
        "[desk_columns]\nWordSource=lemma\nSentenceSource=sentence_source\n"
        "SentenceDestination=sentence_destination\nSentenceSourceIndex=sentence_index\n",
        encoding="utf-8",
    )
    db_path = owner / "worker.db"
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict(
        {
            "storage": {"backend": backend, "sqlite_db_path": str(db_path)},
            "settings": {
                "default_language": "en",
                "default_target_language": "ru",
                "anki_mapping_file": str(mapping),
            },
            "project_structure": {"generated_results_dir": str(owner)},
            "triggers": {
                "run_text_translation": "manual",
                "run_lemma_base_translation": "manual",
                "run_lemma_enrichment": "manual",
            },
            "server": {"update_delivery": "desktop_file", "api_key": "worker-secret"},
        }
    )
    paths: dict[str, Any] = {
        "base_dir": owner,
        "results_dir": owner,
        "generated_results_dir": owner,
        "storage_backend": backend,
        "sqlite_db_path": db_path,
        "anki_mapping_file": mapping,
        "kardenwort_python": Path(sys.executable),
    }
    tsv_source = owner / f"{SESSION_ZID}-owned.en.tsv"
    tsv_source.write_text(
        "WordSource\tSentenceSource\tSentenceDestination\tSentenceSourceIndex\n"
        "owned\tOwned source.\tOwned translation.\t1\n",
        encoding="utf-8",
    )
    return cfg, paths, tsv_source


def test_progressive_storage_owner_context_roundtrip_and_admission_guard(tmp_path: Path):
    owner = tmp_path / "owner"
    foreign = tmp_path / "foreign"
    foreign.mkdir(parents=True, exist_ok=True)

    # 1. progressive_storage_owner resolves SQLite db_path vs TSV parent dir
    cfg_sq, paths_sq, tsv_src = _make_worker_runtime(owner, backend="sqlite")
    sq_owner = desk.progressive_storage_owner(cfg_sq, paths_sq, tsv_path=tsv_src)
    assert sq_owner["backend"] == "sqlite"
    assert sq_owner["path"] == os.path.normcase(str((owner / "worker.db").resolve()))

    cfg_tsv, paths_tsv, _ = _make_worker_runtime(owner, backend="tsv")
    tsv_owner = desk.progressive_storage_owner(cfg_tsv, paths_tsv, tsv_path=tsv_src)
    assert tsv_owner["backend"] == "tsv"
    assert tsv_owner["path"] == os.path.normcase(str(owner.resolve()))

    # 2. encode_runtime / decode_runtime round-trip & fail-fast
    with pytest.raises(ValueError):
        encode_runtime(None, paths_tsv)
    with pytest.raises(json.JSONDecodeError):
        decode_runtime(b"{malformed")

    raw = encode_runtime(cfg_tsv, paths_tsv)
    dec_cfg, dec_paths = decode_runtime(raw)
    assert dec_cfg.get("storage", "backend") == "tsv"
    assert isinstance(dec_paths["base_dir"], Path) and dec_paths["base_dir"] == owner

    # 3. audit_progressive_worker.validate_runtime admits owned and rejects foreign destinations
    desk_path = Path(desk.__file__).resolve()
    args_owned = ["progressive-worker", "--tsv", str(tsv_src), "--runtime-stdin"]
    worker_audit.validate_runtime(desk, cfg_tsv, paths_tsv, args_owned, owner.resolve(), desk_path)
    worker_audit.validate_runtime(desk, cfg_sq, paths_sq, args_owned, owner.resolve(), desk_path)

    # Foreign DB path rejected
    bad_sq_paths = dict(paths_sq, sqlite_db_path=foreign / "foreign.db")
    with pytest.raises(ValueError, match="outside its owner"):
        worker_audit.validate_runtime(desk, cfg_sq, bad_sq_paths, args_owned, owner.resolve(), desk_path)

    # Foreign results dir rejected
    bad_res_paths = dict(paths_tsv, results_dir=foreign, generated_results_dir=foreign)
    with pytest.raises(ValueError, match="outside its owner"):
        worker_audit.validate_runtime(desk, cfg_tsv, bad_res_paths, args_owned, owner.resolve(), desk_path)

    # Escaped relative path rejected
    escaped_dir = owner / ".." / "foreign"
    escaped_paths = dict(paths_tsv, results_dir=escaped_dir, generated_results_dir=escaped_dir)
    with pytest.raises(ValueError, match="outside its owner"):
        worker_audit.validate_runtime(desk, cfg_tsv, escaped_paths, args_owned, owner.resolve(), desk_path)

    # Foreign --tsv source rejected
    foreign_tsv = foreign / f"{SESSION_ZID}-foreign.en.tsv"
    with pytest.raises(ValueError, match="outside its owner"):
        worker_audit.validate_runtime(
            desk, cfg_tsv, paths_tsv, ["progressive-worker", "--tsv", str(foreign_tsv), "--runtime-stdin"],
            owner.resolve(), desk_path,
        )


def test_progressive_worker_subprocess_owned_tsv_sqlite_and_malformed_stdin(tmp_path: Path):
    desk_script = str(Path(desk.__file__).resolve())

    # 1. Owned TSV subprocess completes cleanly and creates .enrichment_done
    tsv_dir = tmp_path / "tsv_worker"
    cfg_tsv, paths_tsv, tsv_src = _make_worker_runtime(tsv_dir, backend="tsv")
    original_bytes = tsv_src.read_bytes()
    cmd_tsv = [
        sys.executable, "-B", desk_script, "progressive-worker",
        "--tsv", str(tsv_src), "--language", "en", "--target-lang", "ru",
        "--prompt", "", "--provider", "google", "--word-empty", "False",
        "--skip-intellifiller", "--runtime-stdin",
    ]
    res_tsv = subprocess.run(
        cmd_tsv,
        input=encode_runtime(cfg_tsv, paths_tsv),
        capture_output=True,
        timeout=20,
        cwd=str(ROOT_DIR),
    )
    assert res_tsv.returncode == 0, res_tsv.stderr.decode(errors="replace")
    assert tsv_src.with_suffix(".enrichment_done").is_file()
    assert tsv_src.read_bytes() == original_bytes
    assert not (tsv_dir / "worker.db").exists()

    # 2. Owned SQLite subprocess marks worker_status == "finished" without creating .enrichment_done
    sq_dir = tmp_path / "sqlite_worker"
    cfg_sq, paths_sq, sq_tsv = _make_worker_runtime(sq_dir, backend="sqlite")
    adapter = desk.SqliteStorageAdapter(config=cfg_sq, resolved_paths=paths_sq)
    adapter.save_session(
        session_zid=SESSION_ZID,
        slug="owned",
        source_language="en",
        target_language="ru",
        source_raw_text="Owned source.",
        text_mode="single",
        headers=["WordSource", "SentenceSource", "SentenceDestination", "SentenceSourceIndex"],
        data_rows=[["owned", "Owned source.", "Owned translation.", "1"]],
    )
    cmd_sq = [
        sys.executable, "-B", desk_script, "progressive-worker",
        "--tsv", str(sq_tsv), "--language", "en", "--target-lang", "ru",
        "--prompt", "", "--provider", "google", "--word-empty", "False",
        "--skip-intellifiller", "--runtime-stdin",
    ]
    res_sq = subprocess.run(
        cmd_sq,
        input=encode_runtime(cfg_sq, paths_sq),
        capture_output=True,
        timeout=20,
        cwd=str(ROOT_DIR),
    )
    assert res_sq.returncode == 0, res_sq.stderr.decode(errors="replace")
    assert adapter.db.get_worker_status(SESSION_ZID)["worker_status"] == "finished"
    assert not sq_tsv.with_suffix(".enrichment_done").exists()

    # 3. Malformed --runtime-stdin fails non-zero with zero side effects
    bad_dir = tmp_path / "malformed_worker"
    _, _, bad_tsv = _make_worker_runtime(bad_dir, backend="tsv")
    res_bad = subprocess.run(
        [
            sys.executable, "-B", desk_script, "progressive-worker",
            "--tsv", str(bad_tsv), "--language", "en", "--target-lang", "ru",
            "--prompt", "", "--provider", "google", "--word-empty", "False",
            "--skip-intellifiller", "--runtime-stdin",
        ],
        input=b"{malformed-runtime-json",
        capture_output=True,
        timeout=20,
        cwd=str(ROOT_DIR),
    )
    assert res_bad.returncode != 0
    assert not bad_tsv.with_suffix(".enrichment_done").exists()


# =============================================================================
# 3. Audio / TTS Runtime + anki-tts-cli Process Reaping & Bounded Workers
# =============================================================================

@pytest.mark.parametrize("bad_timeout", ["0", "-1", "nan", "inf", "-inf", "abc", "61"])
def test_audio_runtime_execution_timeout_validation(bad_timeout: str):
    cfg = configparser.ConfigParser()
    cfg.read_dict({"audio": {"synthesis_timeout": bad_timeout}})
    with pytest.raises(AudioError) as exc_info:
        audio_rt.execution_timeout(cfg)
    assert exc_info.value.code == "CONFIGURATION_ERROR"


def test_audio_runtime_synthesis_literal_flags_host_play_browser_reject_and_redaction(tmp_path: Path):
    fake_tts = FakeTtsCliAdapter.create(tmp_path)
    paths = {"anki_tts_cli": str(fake_tts.script_path), "kardenwort_python": sys.executable}
    cfg = configparser.ConfigParser()
    cfg.read_dict({"audio": {"playback_engine": "stateless_gtts", "synthesis_timeout": "5"}})

    s1, s2 = socket.socketpair()
    try:
        # 1. Synthesize literal hyphen-leading texts cleanly
        for literal in ("--clipboard", "-h"):
            data, content_type = audio_rt.execute_audio(
                {"text": literal, "language": "de"},
                paths,
                cfg,
                s1,
                WindowsJobObject,
                synthesize=True,
            )
            assert content_type == "audio/wav"
            assert data.startswith(b"RIFF")

        calls = fake_tts.read_calls()
        assert len(calls) == 2
        assert all(c["stateless"] is True and c["no_play"] is True and c["lang"] == "de" for c in calls)
        assert [c["text"] for c in calls] == ["--clipboard", "-h"]

        # 2. synthesize=False returns host-play payload without deprecated field
        host_payload = audio_rt.execute_audio(
            {"text": "Hallo", "language": "de"},
            paths,
            cfg,
            s1,
            WindowsJobObject,
            synthesize=False,
        )
        assert host_payload == {
            "ok": True,
            "status": "completed",
            "playback_confirmed": False,
            "text": "Hallo",
            "language": "de",
        }
        assert "deprecated" not in host_payload

        # 3. browser_tts rejects backend synthesis cleanly
        cfg_browser = configparser.ConfigParser()
        cfg_browser.read_dict({"audio": {"playback_engine": "browser_tts"}})
        with pytest.raises(AudioError, match="browser_tts"):
            audio_rt.execute_audio(
                {"text": "Haus", "language": "de"},
                paths,
                cfg_browser,
                s1,
                WindowsJobObject,
                synthesize=True,
            )

        # 4. disconnected() returns False on live socket and True on closed socket (never ValueError)
        assert audio_rt.disconnected(s1) is False
    finally:
        s1.close()
        s2.close()
    assert audio_rt.disconnected(s1) is True

    # 5. redact_diagnostic redacts user text, secrets, and Windows/Unix paths
    diag = audio_rt.redact_diagnostic(
        r"secret_token=abc123 C:\Users\Alice\out.wav /home/alice/x.mp3 MeinGeheimtext",
        user_text="MeinGeheimtext",
    )
    assert "abc123" not in diag
    assert "Alice" not in diag
    assert "/home/alice/x.mp3" not in diag
    assert "MeinGeheimtext" not in diag
    assert "[REDACTED_TEXT]" in diag
    assert "[REDACTED_PATH]" in diag
    assert "[REDACTED]" in diag


def test_audio_runtime_reaps_hung_process_restores_slots_and_handles_release_media_errors(
    tmp_path: Path, monkeypatch
):
    hang_dir = tmp_path / "hang"
    hang_dir.mkdir(parents=True, exist_ok=True)
    fake_hang = FakeTtsCliAdapter.create(hang_dir, mode="hang")
    paths = {"anki_tts_cli": str(fake_hang.script_path), "kardenwort_python": sys.executable}
    cfg = configparser.ConfigParser()
    cfg.read_dict({"audio": {"playback_engine": "anki_tts_cli", "synthesis_timeout": "0.35"}})

    # Capture hung child PID over loopback UDP signal socket
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("127.0.0.1", 0))
    udp.settimeout(3.0)
    sig_port = udp.getsockname()[1]
    monkeypatch.setenv("TWIN_TTS_SIGNAL_PORT", str(sig_port))

    captured_pids: list[int] = []

    def _recv_pid() -> None:
        try:
            payload, _ = udp.recvfrom(64)
            captured_pids.append(int(payload.decode("ascii").strip()))
        except OSError:
            pass

    listener = threading.Thread(target=_recv_pid, daemon=True)
    listener.start()

    s1, s2 = socket.socketpair()
    try:
        with pytest.raises(AudioError) as exc_info:
            audio_rt.execute_audio(
                {"text": "hang", "language": "de"},
                paths,
                cfg,
                s1,
                WindowsJobObject,
                synthesize=True,
            )
        assert exc_info.value.code == "TIMEOUT"
    finally:
        s1.close()
        s2.close()
        udp.close()
        listener.join(timeout=2.0)

    # Child process must be reaped and semaphore slot restored
    if captured_pids:
        assert _wait_until(lambda: not _pid_is_alive(captured_pids[0]), timeout=3.0)
    assert audio_rt._SLOTS._value == 2

    # release_media: POSIX PermissionError (no winerror) propagates cleanly; WinError 5/32 retries
    class _PosixPermissionError(PermissionError):
        def __getattribute__(self, name: str) -> Any:
            if name == "winerror":
                raise AttributeError("no winerror on POSIX")
            return super().__getattribute__(name)

    posix_calls = [0]

    class _PosixOwner:
        def cleanup(self) -> None:
            posix_calls[0] += 1
            raise _PosixPermissionError(errno.EACCES, "Permission denied")

    with pytest.raises(PermissionError):
        audio_rt.release_media(_PosixOwner())
    assert posix_calls[0] == 1

    for winerr in (5, 32):
        attempts = [0]

        class _TransientOwner:
            def cleanup(self, err: int = winerr, counter: list[int] = attempts) -> None:
                counter[0] += 1
                if counter[0] < 3:
                    raise PermissionError(errno.EACCES, f"Transient WinError {err}", None, err)

        audio_rt.release_media(_TransientOwner())
        assert attempts[0] == 3


def test_anki_tts_cli_hardening_redaction_deepcopy_validation_and_bounded_workers(
    tmp_path: Path, monkeypatch
):
    if not CLI_PATH.is_file():
        pytest.skip(f"Sibling anki-tts-cli.py not found at {CLI_PATH}")

    spec = importlib.util.spec_from_file_location("anki_tts_cli_canonical_test", CLI_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # 1. Path redaction preserves trailing diagnostic context
    for raw in (
        r"C:\Users\Alice\a b c d e.mp3 because http/1.1 error",
        "C:/Users/Alice/a b c d e.mp3 because http/1.1 error",
        "/tmp/user dir/a b c d e.mp3 because http/1.1 error",
    ):
        assert mod.redact_text(raw) == "[REDACTED_PATH] because http/1.1 error"

    # 2. load_local_config & _init_local_config deep-copy overrides
    mod.LOCAL_CONFIG_PATH = str(tmp_path / "missing_local_config.json")
    c1 = mod.load_local_config()
    c1["overrides"]["tts_engine"] = "MutatedEngine"
    assert mod.load_local_config()["overrides"] == {}
    assert mod._DEFAULT_LOCAL_CONFIG["overrides"] == {}

    bad_local = tmp_path / "bad_local.json"
    bad_local.write_text("{corrupt", encoding="utf-8")
    mod.LOCAL_CONFIG_PATH = str(bad_local)
    c2 = mod._init_local_config()
    c2["overrides"]["x"] = "y"
    assert mod._DEFAULT_LOCAL_CONFIG["overrides"] == {}

    # 3. audio_dictionary_lang_map rejects non-dict with ValueError
    for bad_map in (None, [], "de", 123):
        with pytest.raises(ValueError, match="audio_dictionary_lang_map"):
            mod._resolve_audio_dict_folder("de", bad_map)

    # 4. _stream_gtts_fallback raises RuntimeError on empty bytes and MemoryError on oversized
    class _EmptyWriteToFp:
        def write_to_fp(self, fp: Any) -> None:
            _ = fp

    class _HugeSave:
        def save(self, path: str) -> None:
            Path(path).write_bytes(b"x" * (mod.MAX_AUDIO_BYTES + 1))

    with pytest.raises(RuntimeError, match="empty"):
        mod._stream_gtts_fallback(_EmptyWriteToFp(), time.monotonic() + 5.0, threading.Event())
    with pytest.raises(MemoryError):
        mod._stream_gtts_fallback(_HugeSave(), time.monotonic() + 5.0, threading.Event())

    # 5. Hung gTTS workers stay strictly bounded by MAX_GTTS_WORKERS and drain back to 0
    silence_bytes = SILENCE_MP3_PATH.read_bytes() if SILENCE_MP3_PATH.is_file() else b"ID3\x03\x00\x00\x00\x00\x00\x00"
    unblock = threading.Event()
    live_lock = threading.Lock()
    live = {"current": 0, "peak": 0}

    class _HungGttsStub:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            _ = (args, kwargs)

        def write_to_fp(self, fp: Any) -> None:
            with live_lock:
                live["current"] += 1
                live["peak"] = max(live["peak"], live["current"])
            try:
                unblock.wait(timeout=5.0)
            finally:
                with live_lock:
                    live["current"] -= 1
            fp.write(silence_bytes)

    monkeypatch.setattr(mod, "gTTS", _HungGttsStub)
    try:
        for _ in range(mod.MAX_GTTS_WORKERS):
            with pytest.raises(TimeoutError):
                mod._synthesize_gtts_bytes_bounded("Haus", "de", 0.05)
        for _ in range(3):
            with pytest.raises(RuntimeError, match="worker ceiling"):
                mod._synthesize_gtts_bytes_bounded("Haus", "de", 0.05)
        assert live["peak"] <= mod.MAX_GTTS_WORKERS
        assert mod._GTTS_ACTIVE_WORKERS == mod.MAX_GTTS_WORKERS
    finally:
        unblock.set()

    assert _wait_until(lambda: mod._GTTS_ACTIVE_WORKERS == 0 and live["current"] == 0, timeout=5.0)


# =============================================================================
# 4. Controller HTTP Readiness, Parallel Background Supervision & Loopback Bind
# =============================================================================

_DELAYED_SIDECAR_SCRIPT = """
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import sys
import time

port = int(sys.argv[1])
started_marker = Path(sys.argv[2])
mode = sys.argv[3]
arg = sys.argv[4]
delay_s = float(sys.argv[5])
started_at = time.monotonic()
probed_marker = started_marker.with_suffix(".probed")


def _is_ready() -> bool:
    if (time.monotonic() - started_at) < delay_s:
        return False
    if mode == "file":
        return Path(arg).exists()
    if mode == "peers":
        return len(list(started_marker.parent.glob("*.started"))) >= int(arg)
    return False


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            if not probed_marker.exists():
                probed_marker.write_text("1", encoding="utf-8")
            if _is_ready():
                body = json.dumps({"status": "ok", "pid": os.getpid()}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
        self.send_response(503)
        self.end_headers()

    def log_message(self, *args):
        pass


class _NonReuseHTTPServer(HTTPServer):
    allow_reuse_address = False


server = _NonReuseHTTPServer(("127.0.0.1", port), _Handler)
started_marker.write_text(str(os.getpid()), encoding="utf-8")
try:
    server.serve_forever(poll_interval=0.05)
finally:
    server.server_close()
"""


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _get_json(
    host: str,
    port: int,
    path: str,
    *,
    token: str = TOKEN,
    timeout: float = 2.0,
) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", path, headers={"X-API-Token": token})
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        return resp.status, json.loads(raw)
    finally:
        conn.close()


def _write_controller_startup_config(root: Path) -> tuple[Path, configparser.ConfigParser, dict[str, Any]]:
    results_dir = root / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    db_path = root / "controller.db"
    config, paths, _, _ = desk.load_config(ROOT_DIR / "config.ini")
    for key in config["environment"]:
        if key in paths:
            config.set("environment", key, str(paths[key]))
    settings_ini = root / "provider-settings.ini"
    secrets_ini = root / "provider-secrets.ini"
    settings_ini.write_text("[Security]\nSecretsPath=provider-secrets.ini\n", encoding="utf-8")
    secrets_ini.write_text("[DeepL]\nKey=fixture-only-key\n", encoding="utf-8")
    config.set("environment", "deepl_settings_file", str(settings_ini))
    ephemeral_spacy = _free_loopback_port()
    ephemeral_trans = _free_loopback_port()
    ephemeral_intelli = _free_loopback_port()
    config.read_dict(
        {
            "settings": {"anki_mapping_file": str(paths["anki_mapping_file"])},
            "storage": {"backend": "sqlite", "sqlite_db_path": str(db_path)},
            "project_structure": {"generated_results_dir": str(results_dir)},
            "services": {
                "spacy_server_url": f"http://127.0.0.1:{ephemeral_spacy}",
                "translation_server_url": f"http://127.0.0.1:{ephemeral_trans}",
                "intellifiller_server_url": f"http://127.0.0.1:{ephemeral_intelli}",
            },
            "pipeline": {
                "fast_connectivity_check_ips": "",
                "progressive_text_translation": "false",
            },
            "server": {
                "enabled": "true",
                "host": "127.0.0.1",
                "port": "0",
                "controller_port": "0",
                "api_key": TOKEN,
                "update_delivery": "controller",
            },
            "wordfill": {"enabled": "false"},
        }
    )
    cfg_path = root / "config.ini"
    with cfg_path.open("w", encoding="utf-8") as stream:
        config.write(stream)
    isolated_paths = dict(paths)
    isolated_paths.update(
        base_dir=root,
        results_dir=results_dir,
        generated_results_dir=results_dir,
        sqlite_db_path=db_path,
        storage_backend="sqlite",
    )
    return cfg_path, config, isolated_paths


def _make_delayed_sidecar(
    root: Path,
    name: str,
    *,
    mode: str,
    arg: str,
    delay_s: float = 0.0,
) -> tuple[SidecarService, Path]:
    script = root / f"{name}_sidecar.py"
    script.write_text(_DELAYED_SIDECAR_SCRIPT, encoding="utf-8")
    marker = root / f"{name}.started"
    port = _free_loopback_port()
    svc = SidecarService(
        name=name,
        port=port,
        launch_cmd=[sys.executable, str(script), str(port), str(marker), mode, arg, str(delay_s)],
        cwd=root,
    )
    return svc, marker


def _cleanup_sidecar_processes(services: dict[str, SidecarService]) -> None:
    for svc in services.values():
        proc = svc.process
        if proc is not None and proc.poll() is None:
            stop_owned_process(proc)


def test_controller_startup_serves_http_immediately_during_slow_sidecar_boot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D1: run_controller serves /api/v1/health and /api/v1/config immediately while slow sidecar boots."""
    case1 = tmp_path / "ready_then_healthy"
    case1.mkdir()
    cfg_path1, _, _ = _write_controller_startup_config(case1)
    release_file1 = case1 / "release_sidecar"
    slow_svc1, marker1 = _make_delayed_sidecar(
        case1, "slow-spacy", mode="file", arg=str(release_file1), delay_s=0.0
    )

    case2 = tmp_path / "shutdown_during_boot"
    case2.mkdir()
    cfg_path2, _, _ = _write_controller_startup_config(case2)
    never_file2 = case2 / "never_released"
    slow_svc2, marker2 = _make_delayed_sidecar(
        case2, "slow-cancel", mode="file", arg=str(never_file2), delay_s=0.0
    )

    state: dict[str, Any] = {
        "services": {slow_svc1.name: slow_svc1},
        "servers": [],
        "supervisors": [],
        "bound": threading.Event(),
        "serving": threading.Event(),
        "abort_serve": threading.Event(),
    }

    class _ObservedServer(ControllerHTTPServer):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            state["servers"].append(self)
            state["bound"].set()

        def serve_forever(self, *args: Any, **kwargs: Any) -> None:
            if state["abort_serve"].is_set():
                return
            state["serving"].set()
            return super().serve_forever(*args, **kwargs)

    class _ObservedSupervisor(ProcessSupervisor):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.services = dict(state["services"])
            state["supervisors"].append(self)

    monkeypatch.setattr(controller, "ControllerHTTPServer", _ObservedServer)
    monkeypatch.setattr(controller, "ProcessSupervisor", _ObservedSupervisor)

    def _run_case(cfg_path: Path, errors: list[BaseException]) -> threading.Thread:
        def _target() -> None:
            try:
                controller.run_controller(
                    SimpleNamespace(config=cfg_path, host="127.0.0.1", port=0, no_sidecars=False)
                )
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=_target, daemon=False)
        thread.start()
        return thread

    # Part 1: HTTP /api/v1/health & /api/v1/config respond immediately before sidecar is healthy,
    # then /api/v1/health transitions healthy: False -> True when sidecar becomes ready.
    errors1: list[BaseException] = []
    runner1 = _run_case(cfg_path1, errors1)
    try:
        assert state["bound"].wait(5.0), "Controller did not bind loopback port"
        server1 = state["servers"][-1]
        port1 = server1.server_port

        h_status, h_body = _get_json("127.0.0.1", port1, "/api/v1/health", timeout=2.0)
        assert h_status == 200
        assert h_body["status"] == "success"
        h_data = h_body["data"]
        assert h_data["ok"] is True
        assert h_data["services"]["slow-spacy"]["healthy"] is False

        c_status, c_body = _get_json("127.0.0.1", port1, "/api/v1/config", timeout=2.0)
        assert c_status == 200
        assert c_body["status"] == "success"
        c_data = c_body["data"]
        assert c_data["ok"] is True
        assert c_data["state_authority"] == "sqlite"
        assert isinstance(c_data.get("default_language"), str) and bool(c_data["default_language"])

        assert _wait_until(lambda: marker1.with_suffix(".probed").is_file(), timeout=5.0)
        child_pid1 = int(marker1.read_text(encoding="utf-8").strip())
        assert _pid_is_alive(child_pid1)

        release_file1.write_text("ready", encoding="utf-8")
        assert _wait_until(
            lambda: _get_json("127.0.0.1", port1, "/api/v1/health", timeout=2.0)[1]["data"]["services"]["slow-spacy"][
                "healthy"
            ]
            is True,
            timeout=5.0,
        )

        server1.shutdown()
        runner1.join(timeout=10.0)
        assert not runner1.is_alive()
        assert errors1 == []
        assert _wait_until(lambda: not _pid_is_alive(child_pid1), timeout=3.0)
    finally:
        release_file1.write_text("cleanup", encoding="utf-8")
        state["abort_serve"].set()
        for sup in state["supervisors"]:
            sup._monitor_stop.set()
        if state["servers"] and state["serving"].is_set() and runner1.is_alive():
            state["servers"][-1].shutdown()
        runner1.join(timeout=10.0)
        _cleanup_sidecar_processes({slow_svc1.name: slow_svc1})

    # Part 2: Shutting down controller while background sidecar startup is still probing 503
    # tears down HTTP and managed child process cleanly with zero orphans or watchdog.
    state["services"] = {slow_svc2.name: slow_svc2}
    state["bound"] = threading.Event()
    state["serving"] = threading.Event()
    state["abort_serve"] = threading.Event()

    errors2: list[BaseException] = []
    runner2 = _run_case(cfg_path2, errors2)
    try:
        assert state["bound"].wait(5.0), "Second controller did not bind loopback port"
        server2 = state["servers"][-1]
        port2 = server2.server_port

        h2_status, h2_body = _get_json("127.0.0.1", port2, "/api/v1/health", timeout=2.0)
        assert h2_status == 200
        assert h2_body["data"]["services"]["slow-cancel"]["healthy"] is False
        assert _wait_until(lambda: marker2.with_suffix(".probed").is_file(), timeout=5.0)
        child_pid2 = int(marker2.read_text(encoding="utf-8").strip())
        assert _pid_is_alive(child_pid2)

        server2.shutdown()
        runner2.join(timeout=8.0)
        assert not runner2.is_alive()
        assert errors2 == []
        sup2 = state["supervisors"][-1]
        assert sup2._monitor_thread is None
        assert _wait_until(lambda: not _pid_is_alive(child_pid2), timeout=3.0)
        if sys.platform == "win32":
            assert sup2.job.job_handle is None
    finally:
        never_file2.write_text("cleanup", encoding="utf-8")
        state["abort_serve"].set()
        for sup in state["supervisors"]:
            sup._monitor_stop.set()
        if len(state["servers"]) >= 2 and state["serving"].is_set() and runner2.is_alive():
            state["servers"][-1].shutdown()
        runner2.join(timeout=10.0)
        _cleanup_sidecar_processes({slow_svc2.name: slow_svc2})


def test_supervisor_start_background_boots_delayed_sidecars_in_parallel(tmp_path: Path) -> None:
    """D2: ProcessSupervisor.start_background returns immediately and boots 3 delayed sidecars concurrently."""
    _, config, paths = _write_controller_startup_config(tmp_path)
    peers_dir = tmp_path / "peers"
    peers_dir.mkdir()
    delay_s = 0.9
    svcs_and_markers = [
        _make_delayed_sidecar(peers_dir, f"peer-{idx}", mode="peers", arg="3", delay_s=delay_s)
        for idx in (1, 2, 3)
    ]
    svcs = [svc for svc, _ in svcs_and_markers]
    markers = [marker for _, marker in svcs_and_markers]
    supervisor = ProcessSupervisor(config, paths, enabled=True)
    supervisor.services = {svc.name: svc for svc in svcs}
    try:
        t0 = time.monotonic()
        startup_thread = supervisor.start_background()
        call_elapsed = time.monotonic() - t0
        assert startup_thread is not None and isinstance(startup_thread, threading.Thread)
        assert call_elapsed < 0.5, f"start_background() blocked for {call_elapsed:.2f}s"

        assert _wait_until(
            lambda: all(svc.is_healthy for svc in svcs)
            and supervisor._monitor_thread is not None
            and supervisor._monitor_thread.is_alive(),
            timeout=10.0,
        ), "Parallel delayed sidecars did not all become healthy with live watchdog"
        total_elapsed = time.monotonic() - t0
        assert _wait_until(lambda: not startup_thread.is_alive(), timeout=3.0)
        assert total_elapsed < 8.0, f"Parallel boot unexpectedly took {total_elapsed:.2f}s"

        spawn_times = [svc.spawn_time for svc in svcs]
        assert all(st > 0 for st in spawn_times)
        assert (max(spawn_times) - min(spawn_times)) < 2.0
        assert all(svc.managed_by_supervisor and svc.is_healthy for svc in svcs)
        pids = [int(m.read_text(encoding="utf-8").strip()) for m in markers]
        assert all(_pid_is_alive(pid) for pid in pids)

        supervisor.stop()
        assert not supervisor._monitor_thread.is_alive()
        assert all(svc.process is not None and svc.process.poll() is not None for svc in svcs)
        assert all(_wait_until(lambda p=pid: not _pid_is_alive(p), timeout=3.0) for pid in pids)
        if sys.platform == "win32":
            assert supervisor.job.job_handle is None
    finally:
        supervisor.stop()
        _cleanup_sidecar_processes(supervisor.services)


def test_supervisor_stop_during_start_background_cancels_cleanly_with_zero_orphans(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D2: stop() during active start_background cancels probes, joins workers, leaves 0 orphans & no watchdog."""
    disabled_dir = tmp_path / "disabled"
    disabled_dir.mkdir()
    _, dis_cfg, dis_paths = _write_controller_startup_config(disabled_dir)
    disabled_sup = ProcessSupervisor(dis_cfg, dis_paths, enabled=False)
    try:
        assert disabled_sup.start_background() is None
    finally:
        disabled_sup.stop()

    cancel_dir = tmp_path / "cancel_active"
    cancel_dir.mkdir()
    _, config, paths = _write_controller_startup_config(cancel_dir)
    never_file = cancel_dir / "never_released"
    svcs_and_markers = [
        _make_delayed_sidecar(cancel_dir, f"cancel-{idx}", mode="file", arg=str(never_file), delay_s=0.0)
        for idx in (1, 2, 3)
    ]
    svcs = [svc for svc, _ in svcs_and_markers]
    markers = [marker for _, marker in svcs_and_markers]
    supervisor = ProcessSupervisor(config, paths, enabled=True)
    supervisor.services = {svc.name: svc for svc in svcs}
    try:
        startup_thread = supervisor.start_background()
        assert startup_thread is not None
        assert startup_thread is supervisor._startup_thread
        assert _wait_until(lambda: all(m.with_suffix(".probed").is_file() for m in markers), timeout=8.0)

        pids = [int(m.read_text(encoding="utf-8").strip()) for m in markers]
        assert all(_pid_is_alive(pid) for pid in pids)
        assert all(svc.process is not None and svc.process.poll() is None for svc in svcs)

        stop_errors: list[BaseException] = []

        def _do_stop() -> None:
            try:
                supervisor.stop()
            except BaseException as exc:
                stop_errors.append(exc)

        stopper = threading.Thread(target=_do_stop, daemon=False)
        stopper.start()
        stopper.join(timeout=5.0)
        assert not stopper.is_alive(), "supervisor.stop() did not complete within 5s"
        assert stop_errors == []

        assert not startup_thread.is_alive()
        lingering = [t.name for t in threading.enumerate() if t.name.startswith("SidecarSpawn-cancel-")]
        assert lingering == []
        assert supervisor._monitor_thread is None
        assert supervisor._monitor_stop.is_set()
        assert all(svc.process is not None and svc.process.poll() is not None for svc in svcs)
        assert all(_wait_until(lambda p=pid: not _pid_is_alive(p), timeout=3.0) for pid in pids)
        if sys.platform == "win32":
            assert supervisor.job.job_handle is None

        # Repeated stop remains safe and idempotent.
        supervisor.stop()
    finally:
        supervisor.stop()
        _cleanup_sidecar_processes(supervisor.services)

    # Unexpected startup worker error surfaces cleanly via stop() and never wedges follow-up cleanup.
    err_dir = tmp_path / "startup_error"
    err_dir.mkdir()
    _, err_cfg, err_paths = _write_controller_startup_config(err_dir)
    err_sup = ProcessSupervisor(err_cfg, err_paths, enabled=True)
    err_sup.services = {}

    def _boom(_generation: int, _stop_event: threading.Event) -> None:
        raise RuntimeError("synthetic background startup error")

    monkeypatch.setattr(err_sup, "_spawn_services_parallel", _boom)
    try:
        err_thread = err_sup.start_background()
        assert err_thread is not None
        assert _wait_until(lambda: not err_thread.is_alive(), timeout=3.0)
        with pytest.raises(BaseExceptionGroup, match="Supervisor disposal failed") as caught:
            err_sup.stop()
        assert any("synthetic background startup error" in str(exc) for exc in caught.value.exceptions)
        err_sup.stop()
    finally:
        err_sup.stop()


def test_controller_http_server_bind_bypasses_socket_getfqdn(monkeypatch: pytest.MonkeyPatch) -> None:
    """D3: ControllerHTTPServer.server_bind sets server_name/server_port directly without socket.getfqdn."""
    fqdn_calls: list[str] = []

    def _forbid_getfqdn(name: str = "") -> str:
        fqdn_calls.append(name)
        raise AssertionError(f"ControllerHTTPServer.server_bind() must not call socket.getfqdn({name!r})")

    monkeypatch.setattr(socket, "getfqdn", _forbid_getfqdn)

    for host in ("127.0.0.1", "localhost"):
        srv = ControllerHTTPServer((host, 0), BaseHTTPRequestHandler)
        try:
            assert fqdn_calls == []
            assert srv.server_name == str(srv.server_address[0])
            assert srv.server_port == srv.socket.getsockname()[1] > 0
            assert srv.allow_reuse_address is False
        finally:
            srv.server_close()

    if socket.has_ipv6:
        ipv6_supported = False
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
                probe.bind(("::1", 0))
                ipv6_supported = True
        except OSError:
            ipv6_supported = False
        if ipv6_supported:
            srv6 = ControllerHTTPServer(("::1", 0), BaseHTTPRequestHandler)
            try:
                assert fqdn_calls == []
                assert srv6.server_name == "::1"
                assert srv6.server_port == srv6.socket.getsockname()[1] > 0
            finally:
                srv6.server_close()
