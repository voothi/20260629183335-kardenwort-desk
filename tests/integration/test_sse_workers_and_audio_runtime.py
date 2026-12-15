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
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterator
import urllib.parse

import pytest

from kardenwort_audio import AudioError
import kardenwort_audio_runtime as audio_rt
from kardenwort_controller import (
    ControllerRequestHandler,
    ProcessSupervisor,
    SessionArbiter,
    WindowsJobObject,
    _controller_runtime,
)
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
            "storage": {"backend": "sqlite", "sqlite_db_path": str(db_path), "fallback_to_tsv": "false"},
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
            "storage": {"backend": backend, "sqlite_db_path": str(db_path), "fallback_to_tsv": "false"},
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
