"""Phase 1 defect-reproduction tests for Piper timeout validation, BaseException reaping,
forward-slash path redaction, uncached temp cleanup, and _BoundedStderrDrain lock safety.

Change: 20261127194159-fix-tts-cli-piper-timeout-cleanup-and-runtime-tests
Spec: specs/audio-playback/spec.md
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from unittest.mock import patch

import pytest

from kardenwort_audio import media_type
from kardenwort_audio_runtime import _BoundedStderrDrain
from tests.test_audio_cli_concurrency_and_timeout_contracts import (
    gtts_server,  # noqa: F401
    owned_cli,  # noqa: F401
)


ROOT = Path(__file__).resolve().parent.parent
CLI_PATH = ROOT.parent / "20260119103526-anki-tts-cli" / "anki-tts-cli.py"


def _load_cli_module():
    spec = importlib.util.spec_from_file_location("anki_tts_cli_timeout_cleanup", CLI_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _pid_is_alive(pid: int) -> bool:
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x00100000, False, int(pid))
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(handle, 0) != 0
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _wait_for_file(path: Path, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    poll = threading.Event()
    while time.monotonic() < deadline:
        if path.is_file() and path.stat().st_size > 0:
            return True
        poll.wait(0.01)
    return path.is_file() and path.stat().st_size > 0


@pytest.mark.parametrize(
    "bad_timeout",
    [-5, 0, float("nan"), float("inf"), float("-inf"), True, False, "abc", None, 61.0, "61", "-5", "0"],
)
def test_run_piper_tts_rejects_invalid_timeout_fail_fast(tmp_path, bad_timeout):
    """run_piper_tts must reject invalid/non-finite/bool/out-of-range timeouts with ValueError without spawning Piper."""
    mod = _load_cli_module()
    launched = tmp_path / "piper_should_not_launch.marker"
    fake_piper = tmp_path / "fast_piper.py"
    fake_piper.write_text(
        f"with open({str(launched)!r}, 'w', encoding='utf-8') as fh:\n"
        "    fh.write('launched')\n",
        encoding="utf-8",
    )
    out_file = tmp_path / "piper_invalid_timeout.wav"
    conf = {
        "piper_python_path": sys.executable,
        "piper_script_path": str(fake_piper),
        "piper_timeout_sec": bad_timeout,
    }
    with pytest.raises(ValueError):
        mod.run_piper_tts("Haus", "de", str(out_file), conf)
    assert not launched.exists(), f"Piper was spawned despite invalid piper_timeout_sec={bad_timeout!r}"
    assert not out_file.exists()


def test_run_piper_tts_reaps_child_process_on_base_exception(tmp_path):
    """run_piper_tts must terminate and reap its real child subprocess when BaseException interrupts wait."""
    mod = _load_cli_module()
    marker = tmp_path / "piper_reap.pid"
    fake_piper = tmp_path / "hanging_piper.py"
    fake_piper.write_text(
        "import os, threading\n"
        f"with open({str(marker)!r}, 'w', encoding='utf-8') as fh:\n"
        "    fh.write(str(os.getpid()))\n"
        "threading.Event().wait(30.0)\n",
        encoding="utf-8",
    )
    out_file = tmp_path / "piper_interrupted.wav"
    conf = {
        "piper_python_path": sys.executable,
        "piper_script_path": str(fake_piper),
        "piper_timeout_sec": 5.0,
    }

    real_popen = subprocess.Popen
    spawned = {}

    def _observed_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        spawned["proc"] = proc
        orig_wait = proc.wait
        state = {"first_wait": True}

        def _interrupting_wait(*wargs, **wkwargs):
            if state["first_wait"]:
                state["first_wait"] = False
                assert _wait_for_file(marker, timeout=2.0), "Fake Piper child did not write PID marker"
                raise KeyboardInterrupt("simulated BaseException during Piper wait")
            return orig_wait(*wargs, **wkwargs)

        proc.wait = _interrupting_wait
        return proc

    try:
        with patch.object(mod.subprocess, "Popen", side_effect=_observed_popen):
            with pytest.raises(KeyboardInterrupt):
                mod.run_piper_tts("Haus", "de", str(out_file), conf)

        proc = spawned.get("proc")
        assert proc is not None, "Expected real Piper subprocess to be spawned"
        assert marker.is_file()
        child_pid = int(marker.read_text(encoding="utf-8").strip())
        assert proc.poll() is not None, "Piper child was left running after BaseException"
        assert not _pid_is_alive(child_pid), f"Piper child PID {child_pid} remained alive after BaseException"
        assert not out_file.exists()
        assert not list(tmp_path.glob(".tts_stage_*.wav"))
    finally:
        proc = spawned.get("proc")
        if proc is not None and proc.poll() is None:
            proc.kill()
            subprocess.Popen.wait(proc, timeout=5)


def test_redact_text_masks_forward_and_backslash_windows_paths():
    """anki-tts-cli redact_text must redact both C:/... and C:\\... Windows paths including drive letters."""
    mod = _load_cli_module()
    sample = "Synthesis error at C:/Users/secret/file.wav, C:/private/clip.wav, and D:\\private\\audio.mp3"
    redacted = mod.redact_text(sample)
    assert "C:/Users/secret/file.wav" not in redacted
    assert "C:/private/clip.wav" not in redacted
    assert "D:\\private\\audio.mp3" not in redacted
    assert "C:[REDACTED_PATH]" not in redacted
    assert redacted == "Synthesis error at [REDACTED_PATH], [REDACTED_PATH], and [REDACTED_PATH]"


@pytest.mark.parametrize("engine", ["Piper", "gTTS"])
def test_uncached_no_play_output_cleans_up_ephemeral_temp_files(owned_cli, gtts_server, tmp_path, engine):
    """Uncached --no-play --output synthesis must publish <dest> and delete ephemeral %TEMP% tts files."""
    gtts_server.mode = "ok"
    owned_temp = tmp_path / f"owned_temp_{engine.lower()}"
    owned_temp.mkdir()
    out_file = tmp_path / f"published_{engine.lower()}.media"

    owned_cli.write_donor_config(
        {
            "tts_engine": engine,
            "piper_enabled": engine == "Piper",
            "gtts_enabled": engine == "gTTS",
            "persistent_cache_enabled": False,
            "piper_cache_enabled": False,
            "gtts_cache_enabled": False,
            "gtts_timeout_sec": 2.0,
            "piper_timeout_sec": 5.0,
        }
    )

    result = owned_cli.run_cli(
        ["--no-play", "--output", str(out_file), "--", "Haus", "de"],
        gtts_url=gtts_server.url,
        timeout=5.0,
        extra_env={"TMP": str(owned_temp), "TEMP": str(owned_temp)},
    )

    assert result.returncode == 0, f"CLI failed for {engine}: rc={result.returncode} stderr={result.stderr}"
    assert out_file.is_file()
    expected_mime = "audio/wav" if engine == "Piper" else "audio/mpeg"
    assert media_type(out_file.read_bytes()) == expected_mime
    leaked = sorted(p.name for p in owned_temp.iterdir())
    assert leaked == [], f"Ephemeral %TEMP% artifacts leaked for {engine}: {leaked}"


def test_uncached_no_play_output_failure_leaves_no_ephemeral_temp_files(owned_cli, tmp_path):
    """Failed uncached --no-play --output synthesis must leave zero ephemeral files in owned %TEMP%."""
    owned_temp = tmp_path / "owned_temp_fail"
    owned_temp.mkdir()
    out_file = tmp_path / "failed_piper.wav"

    owned_cli.write_donor_config(
        {
            "tts_engine": "Piper",
            "piper_enabled": True,
            "gtts_enabled": False,
            "persistent_cache_enabled": False,
            "piper_cache_enabled": False,
            "piper_timeout_sec": 5.0,
        }
    )

    result = owned_cli.run_cli(
        ["--no-play", "--output", str(out_file), "--", "Haus", "de"],
        timeout=5.0,
        extra_env={"TMP": str(owned_temp), "TEMP": str(owned_temp), "TEST_PIPER_FAIL": "1"},
    )

    assert result.returncode != 0
    assert not out_file.exists()
    leaked = sorted(p.name for p in owned_temp.iterdir())
    assert leaked == [], f"Ephemeral %TEMP% artifacts leaked on failure: {leaked}"


def test_bounded_stderr_drain_synchronizes_concurrent_append_and_finish():
    """_BoundedStderrDrain.finish() must synchronize with _append() so concurrent reads never see untrimmed buffers or raise BufferError."""
    limit = 64
    mid_extend = threading.Event()
    release_extend = threading.Event()
    stop_pipe = threading.Event()

    class _PausingChunk:
        def __iter__(self):
            for _ in range(100):
                yield ord("A")
            mid_extend.set()
            release_extend.wait(timeout=2.0)
            for _ in range(28):
                yield ord("B")

    class _ControlledPipe:
        def __init__(self):
            self._calls = 0

        def read(self, _n):
            self._calls += 1
            if self._calls == 1:
                return _PausingChunk()
            stop_pipe.wait(timeout=2.0)
            return b""

        def close(self):
            pass

    drain = _BoundedStderrDrain(_ControlledPipe(), limit=limit)
    reader_done = threading.Event()
    reader_results = []
    reader_errors = []

    def _reader():
        try:
            reader_results.append(drain.finish(timeout=0.0))
        except BaseException as exc:
            reader_errors.append(exc)
        finally:
            reader_done.set()

    reader = threading.Thread(target=_reader, daemon=True)
    try:
        assert mid_extend.wait(timeout=2.0), "Drain thread did not enter _append"
        reader.start()
        raced_before_release = reader_done.wait(timeout=0.1)
        release_extend.set()
        assert reader_done.wait(timeout=2.0), "Reader thread deadlocked waiting for finish()"
        stop_pipe.set()
        drain._thread.join(timeout=2.0)
    finally:
        release_extend.set()
        stop_pipe.set()
        reader.join(timeout=2.0)
        drain._thread.join(timeout=2.0)

    assert reader_errors == [], f"finish() raised during concurrent _append: {reader_errors!r}"
    assert not raced_before_release, (
        f"finish() read _buf without synchronization while _append was mid-mutation; "
        f"len={len(reader_results[0]) if reader_results else None}"
    )
    assert len(reader_results) == 1
    assert len(reader_results[0]) == limit
    assert reader_results[0] == ("A" * (limit - 28)) + ("B" * 28)

    # Real OS pipe concurrent read/write smoke check
    r_fd, w_fd = os.pipe()
    r_pipe = os.fdopen(r_fd, "rb", buffering=0)
    w_pipe = os.fdopen(w_fd, "wb", buffering=0)
    writer_done = threading.Event()
    os_drain = _BoundedStderrDrain(r_pipe, limit=128)

    def _writer():
        try:
            for _ in range(64):
                w_pipe.write(b"X" * 512)
        finally:
            w_pipe.close()
            writer_done.set()

    writer = threading.Thread(target=_writer, daemon=True)
    writer.start()
    try:
        while not writer_done.is_set():
            snap = os_drain.finish(timeout=0.0)
            assert len(snap.encode("utf-8")) <= 128
        final_snap = os_drain.finish(timeout=2.0)
        assert len(final_snap.encode("utf-8")) == 128
    finally:
        writer.join(timeout=2.0)
        os_drain._thread.join(timeout=2.0)


def test_reap_subprocess_absorbs_wait_timeout_expired():
    """_reap_subprocess must catch subprocess.TimeoutExpired so it never escapes finally:."""
    mod = _load_cli_module()

    class _HangingProc:
        pid = None

        def poll(self):
            return None

        def kill(self):
            pass

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired(cmd="piper", timeout=timeout or 5)

    joined = []

    class _FakeThread:
        def join(self, timeout=None):
            joined.append(timeout)

    mod._reap_subprocess(_HangingProc(), _FakeThread())
    assert joined == [1.0]


def test_run_piper_tts_timeout_wait_expired_and_single_drain_join(tmp_path):
    """On Piper timeout, run_piper_tts must return False even if reap wait times out and join drain_thread once."""
    mod = _load_cli_module()
    fake_piper = tmp_path / "hanging_piper.py"
    fake_piper.write_text("import time; time.sleep(0.01)\n", encoding="utf-8")
    out_file = tmp_path / "piper_timeout_reap.wav"
    conf = {
        "piper_python_path": sys.executable,
        "piper_script_path": str(fake_piper),
        "piper_timeout_sec": 0.2,
    }

    join_calls = []
    real_start_drain = mod._start_stderr_drain

    def _tracked_drain(pipe, max_bytes=65536):
        thread, chunks = real_start_drain(pipe, max_bytes=max_bytes)
        orig_join = thread.join

        def _counting_join(timeout=None):
            join_calls.append(timeout)
            return orig_join(timeout=timeout)

        thread.join = _counting_join
        return thread, chunks

    class _StubbornProc:
        pid = 999999

        def __init__(self, *args, **kwargs):
            self.stderr = io.BytesIO(b"")

        def poll(self):
            return None

        def kill(self):
            pass

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired(cmd="piper", timeout=timeout or 0.2)

    import io
    with patch.object(mod, "_start_stderr_drain", side_effect=_tracked_drain), \
         patch.object(mod, "_terminate_windows_process_tree"), \
         patch.object(mod.subprocess, "Popen", side_effect=_StubbornProc):
        ok = mod.run_piper_tts("Haus", "de", str(out_file), conf)

    assert ok is False
    assert len(join_calls) == 1, f"Expected drain_thread.join once on timeout, got {len(join_calls)}"


@pytest.mark.parametrize("failing_op", ["read", "close"])
def test_start_stderr_drain_guards_oserror_during_read_and_close(failing_op):
    """_start_stderr_drain must catch OSError in pipe.read and pipe.close without uncaught daemon tracebacks."""
    mod = _load_cli_module()
    thread_errors = []
    orig_excepthook = threading.excepthook

    def _capture_excepthook(args):
        thread_errors.append(args.exc_value)

    class _FailingPipe:
        def __init__(self):
            self.closed = False

        def read(self, _n):
            if failing_op == "read":
                raise OSError("simulated broken stderr pipe")
            return b""

        def close(self):
            self.closed = True
            if failing_op == "close":
                raise OSError("simulated close EBADF")

    pipe = _FailingPipe()
    threading.excepthook = _capture_excepthook
    try:
        thread, _chunks = mod._start_stderr_drain(pipe)
        thread.join(timeout=2.0)
    finally:
        threading.excepthook = orig_excepthook

    assert not thread.is_alive()
    assert pipe.closed is True
    assert thread_errors == [], f"Uncaught exception in stderr drain thread ({failing_op}): {thread_errors!r}"


def test_tts_cli_reaping_helpers_meet_complexity_ceiling():
    """_terminate_windows_process_tree and _reap_subprocess must satisfy CC <= 7."""
    import ast
    from tests.test_intent_architecture import complexity, functions

    tree = ast.parse(CLI_PATH.read_text(encoding="utf-8"))
    names = {"_terminate_windows_process_tree", "_reap_subprocess"}
    measured = {node.name: complexity(node) for node in functions(tree) if node.name in names}
    assert set(measured) == names
    assert max(measured.values()) <= 7, f"TTS CLI reaping helpers exceed CC <= 7: {measured}"
