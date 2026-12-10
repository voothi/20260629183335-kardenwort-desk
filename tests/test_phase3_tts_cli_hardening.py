"""Phase 3 hardening tests for anki-tts-cli.py (OpenSpec change 20261208095807).

Covers:
  1. Corrupt local or donor config.json failing fast with redacted error (no silent revert to gTTS).
  2. get_cache_dir OSError failing fast (never silently returning None / temp fallback).
  3. Blocked gTTS connect/DNS/TLS and fallback write_to_fp/save paths releasing
     _GTTS_ACTIVE_WORKERS without permanent worker-slot starvation while preserving
     live concurrency ceiling.
  4. _IPv4HTTPAdapter.proxy_manager_for preserving IPv4 source_address under proxies.
  5. Multi-segment '|||' combined with --output failing fast.
  6. Rejecting '..' and path separators in find_in_audio_dictionary language/folder.
  7. Validating audio_dictionary_cycle_limit as a positive integer.
  8. POSIX Piper launching with start_new_session=True and reaping process group via os.killpg.
  9. _PATH_PATTERN redacting Windows and POSIX paths containing spaces.
 10. AST CC <= 7 ceiling on all Phase 3 new/extracted helpers in anki-tts-cli.py.
"""
from __future__ import annotations

import ast
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from tests.test_audio_cli_concurrency_and_timeout_contracts import (
    SILENCE_MP3,
    _make_tagged_mp3,
    gtts_server,  # noqa: F401
    owned_cli,  # noqa: F401
)
from tests.test_intent_architecture import complexity, functions


ROOT = Path(__file__).resolve().parent.parent
CLI_PATH = ROOT.parent / "20260119103526-anki-tts-cli" / "anki-tts-cli.py"


def _load_cli_module(name: str = "anki_tts_cli_phase3"):
    spec = importlib.util.spec_from_file_location(name, CLI_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. Corrupt local or donor config.json fails fast (no silent gTTS fallback)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_donor", ["{not valid json", "[1, 2, 3]"])
def test_corrupt_donor_config_fails_fast_without_reverting_to_gtts(owned_cli, gtts_server, tmp_path, bad_donor):
    gtts_server.mode = "ok"
    gtts_server.request_count = 0
    (owned_cli.addon_dir / "config.json").write_text(bad_donor, encoding="utf-8")
    out_file = tmp_path / "corrupt_donor.mp3"

    result = owned_cli.run_cli(
        ["--no-play", "--output", str(out_file), "--", "Haus", "de"],
        gtts_url=gtts_server.url,
        timeout=5.0,
    )

    assert result.returncode != 0, f"CLI silently succeeded on corrupt donor config: {result.stdout}"
    assert not out_file.exists()
    assert gtts_server.request_count == 0, "Corrupt donor config silently fell back to gTTS"
    assert result.stderr.strip()
    assert str(owned_cli.addon_dir) not in result.stderr


@pytest.mark.parametrize("bad_local", ["{bad local json", "[\"not-an-object\"]"])
def test_corrupt_local_config_fails_fast_with_redacted_error(owned_cli, gtts_server, tmp_path, bad_local):
    gtts_server.mode = "ok"
    gtts_server.request_count = 0
    (owned_cli.cli_dir / "config.json").write_text(bad_local, encoding="utf-8")
    out_file = tmp_path / "corrupt_local.mp3"

    result = owned_cli.run_cli(
        ["--no-play", "--output", str(out_file), "--", "Haus", "de"],
        gtts_url=gtts_server.url,
        timeout=5.0,
    )

    assert result.returncode != 0, f"CLI silently succeeded on corrupt local config: {result.stdout}"
    assert not out_file.exists()
    assert gtts_server.request_count == 0
    assert result.stderr.strip()
    assert "Traceback" not in result.stderr
    assert str(owned_cli.cli_dir) not in result.stderr

    # Direct load_local_config() must also raise RuntimeError
    mod = _load_cli_module("anki_tts_cli_corrupt_local")
    mod.LOCAL_CONFIG_PATH = str(owned_cli.cli_dir / "config.json")
    with pytest.raises(RuntimeError):
        mod.load_local_config()


# ---------------------------------------------------------------------------
# 2. get_cache_dir OSError fails fast (no silent None / temp fallback)
# ---------------------------------------------------------------------------

def test_get_cache_dir_oserror_fails_fast_without_temp_fallback(owned_cli, gtts_server, tmp_path):
    mod = _load_cli_module("anki_tts_cli_cache_err")
    blocked_file = tmp_path / "blocked_cache_file"
    blocked_file.write_text("not a directory", encoding="utf-8")

    with pytest.raises(RuntimeError, match="Persistent cache"):
        mod.get_cache_dir({
            "persistent_cache_enabled": True,
            "persistent_cache_path": str(blocked_file),
        })

    # End-to-end CLI check: must exit non-zero and leave owned temp clean
    owned_temp = tmp_path / "owned_temp_cache_fail"
    owned_temp.mkdir()
    out_file = tmp_path / "cache_fail.mp3"
    owned_cli.write_donor_config({
        "tts_engine": "gTTS",
        "gtts_enabled": True,
        "piper_enabled": False,
        "persistent_cache_enabled": True,
        "persistent_cache_path": str(blocked_file),
    })
    result = owned_cli.run_cli(
        ["--no-play", "--output", str(out_file), "--", "Haus", "de"],
        gtts_url=gtts_server.url,
        timeout=5.0,
        extra_env={"TMP": str(owned_temp), "TEMP": str(owned_temp)},
    )
    assert result.returncode != 0
    assert not out_file.exists()
    assert list(owned_temp.iterdir()) == []


# ---------------------------------------------------------------------------
# 3. Blocked gTTS connect/fallback releases _GTTS_ACTIVE_WORKERS without starvation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("stub_kind", ["write_to_fp", "save", "blocked_connect"])
def test_blocked_gtts_paths_release_worker_slots_and_never_starve(monkeypatch, stub_kind):
    mod = _load_cli_module(f"anki_tts_cli_slots_{stub_kind}")
    unblock = threading.Event()
    mode = {"hang": True}

    class _WriteToFpStub:
        def __init__(self, *args, **kwargs):
            pass

        def write_to_fp(self, fp):
            if mode["hang"]:
                unblock.wait(timeout=5.0)
            fp.write(SILENCE_MP3)

    class _SaveStub:
        def __init__(self, *args, **kwargs):
            pass

        def save(self, path):
            if mode["hang"]:
                unblock.wait(timeout=5.0)
            Path(path).write_bytes(SILENCE_MP3)

    class _PreparedReqStub:
        def __init__(self, *args, **kwargs):
            pass

        def _prepare_requests(self):
            return [object()]

    class _FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def mount(self, prefix, adapter):
            pass

        def send(self, pr, **kwargs):
            if mode["hang"]:
                unblock.wait(timeout=5.0)
                raise TimeoutError("unblocked after timeout")
            raise AssertionError("not reached in healthy mode")

        def close(self):
            pass

    try:
        if stub_kind == "write_to_fp":
            monkeypatch.setattr(mod, "gTTS", _WriteToFpStub)
        elif stub_kind == "save":
            monkeypatch.setattr(mod, "gTTS", _SaveStub)
        else:
            monkeypatch.setattr(mod, "gTTS", _PreparedReqStub)
            monkeypatch.setattr(mod.requests, "Session", _FakeSession)

        # First MAX_GTTS_WORKERS hung calls time out while holding live worker slots
        for expected_active in range(1, mod.MAX_GTTS_WORKERS + 1):
            with pytest.raises(TimeoutError):
                mod._synthesize_gtts_bytes_bounded("Haus", "de", 0.08)
            assert mod._GTTS_ACTIVE_WORKERS == expected_active

        # While MAX_GTTS_WORKERS hung threads remain alive, excess calls MUST fail fast without spawning more threads
        with pytest.raises(RuntimeError, match="worker ceiling"):
            mod._synthesize_gtts_bytes_bounded("Haus", "de", 0.08)
        assert mod._GTTS_ACTIVE_WORKERS == mod.MAX_GTTS_WORKERS

        # Once hung workers finish, slots drain cleanly back to 0 and healthy synthesis succeeds
        unblock.set()
        wait_event = threading.Event()
        for _ in range(200):
            if mod._GTTS_ACTIVE_WORKERS == 0:
                break
            wait_event.wait(0.01)
        assert mod._GTTS_ACTIVE_WORKERS == 0

        mode["hang"] = False
        if stub_kind == "blocked_connect":
            monkeypatch.setattr(mod, "gTTS", _WriteToFpStub)
        data = mod._synthesize_gtts_bytes_bounded("Haus", "de", 1.0)
        assert data == SILENCE_MP3
        assert mod._GTTS_ACTIVE_WORKERS == 0
    finally:
        unblock.set()


def test_gtts_concurrency_ceiling_still_rejects_excess_live_requests(monkeypatch):
    mod = _load_cli_module("anki_tts_cli_ceiling")
    entered = threading.Barrier(mod.MAX_GTTS_WORKERS + 1, timeout=5.0)
    release = threading.Event()

    class _HoldingStub:
        def __init__(self, *args, **kwargs):
            pass

        def write_to_fp(self, fp):
            entered.wait(timeout=5.0)
            release.wait(timeout=5.0)
            fp.write(SILENCE_MP3)

    monkeypatch.setattr(mod, "gTTS", _HoldingStub)
    results = []
    threads = [
        threading.Thread(
            target=lambda: results.append(mod._synthesize_gtts_bytes_bounded("Haus", "de", 2.0)),
            daemon=True,
        )
        for _ in range(mod.MAX_GTTS_WORKERS)
    ]
    try:
        for t in threads:
            t.start()
        entered.wait(timeout=5.0)
        with pytest.raises(RuntimeError, match="worker ceiling"):
            mod._synthesize_gtts_bytes_bounded("Haus", "de", 1.0)
    finally:
        release.set()
        for t in threads:
            t.join(timeout=5.0)

    assert len(results) == mod.MAX_GTTS_WORKERS
    assert mod._GTTS_ACTIVE_WORKERS == 0


# ---------------------------------------------------------------------------
# 4. _IPv4HTTPAdapter.proxy_manager_for enforces IPv4 under proxies
# ---------------------------------------------------------------------------

def test_ipv4_http_adapter_binds_source_address_in_proxy_manager():
    mod = _load_cli_module("anki_tts_cli_proxy")
    adapter = mod._IPv4HTTPAdapter()
    pm = adapter.proxy_manager_for("http://127.0.0.1:8888")
    assert pm.connection_pool_kw.get("source_address") == ("0.0.0.0", 0)


# ---------------------------------------------------------------------------
# 5. Multi-segment '|||' combined with --output fails fast
# ---------------------------------------------------------------------------

def test_multi_segment_delimiter_with_output_flag_fails_fast(owned_cli, gtts_server, tmp_path):
    gtts_server.mode = "ok"
    gtts_server.request_count = 0
    out_file = tmp_path / "multi_segment.mp3"
    owned_cli.write_donor_config({
        "tts_engine": "gTTS",
        "gtts_enabled": True,
        "piper_enabled": False,
        "persistent_cache_enabled": False,
    })

    result = owned_cli.run_cli(
        ["--no-play", "--output", str(out_file), "--", "eins ||| zwei", "de"],
        gtts_url=gtts_server.url,
        timeout=5.0,
    )

    assert result.returncode != 0
    assert not out_file.exists()
    assert gtts_server.request_count == 0
    assert "--output" in result.stderr or "|||" in result.stderr


# ---------------------------------------------------------------------------
# 6 & 7. Audio dictionary traversal rejection & cycle_limit validation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_lang", ["..", "../escape", "..\\escape", "de/../../escape", "/etc", "C:evil"])
def test_find_in_audio_dictionary_rejects_traversal_in_lang_and_lang_map(tmp_path, bad_lang):
    mod = _load_cli_module("anki_tts_cli_traversal")
    forvo_root = tmp_path / "forvo"
    escape_dir = tmp_path / "escape" / "sp1"
    good_dir = forvo_root / "[German]" / "sp1"
    escape_dir.mkdir(parents=True)
    good_dir.mkdir(parents=True)
    (escape_dir / "haus.mp3").write_bytes(_make_tagged_mp3("ESCAPED"))
    good_mp3 = good_dir / "haus.mp3"
    good_mp3.write_bytes(_make_tagged_mp3("SAFE"))

    conf = {
        "audio_dictionary_enabled": True,
        "audio_dictionary_path": str(forvo_root),
        "audio_dictionary_lang_map": {"de": "[German]"},
        "audio_dictionary_cycle_enabled": False,
        "persistent_cache_enabled": False,
    }
    with pytest.raises(ValueError):
        mod.find_in_audio_dictionary("Haus", bad_lang, conf)

    # Malicious lang_map target must also be rejected
    bad_map_conf = dict(conf, audio_dictionary_lang_map={"de": "../escape"})
    with pytest.raises(ValueError):
        mod.find_in_audio_dictionary("Haus", "de", bad_map_conf)

    # Positive control: literal [German] folder remains valid
    found = mod.find_in_audio_dictionary("Haus", "de", conf)
    assert found is not None and Path(found).resolve() == good_mp3.resolve()


@pytest.mark.parametrize("bad_limit", [None, "2", "abc", True, False, 0, -3, 1.5])
def test_audio_dictionary_cycle_limit_validates_positive_int(tmp_path, bad_limit):
    mod = _load_cli_module("anki_tts_cli_cycle_limit")
    forvo_root = tmp_path / "forvo"
    sp1 = forvo_root / "de" / "sp1"
    sp1.mkdir(parents=True)
    (sp1 / "haus.mp3").write_bytes(_make_tagged_mp3("SP1"))

    conf = {
        "audio_dictionary_enabled": True,
        "audio_dictionary_path": str(forvo_root),
        "audio_dictionary_cycle_enabled": True,
        "audio_dictionary_cycle_limit": bad_limit,
        "persistent_cache_enabled": False,
    }
    with pytest.raises(ValueError, match="audio_dictionary_cycle_limit"):
        mod.find_in_audio_dictionary("Haus", "de", conf)

    # Positive controls: omitted and positive ints succeed
    ok_conf_default = dict(conf)
    ok_conf_default.pop("audio_dictionary_cycle_limit")
    assert mod.find_in_audio_dictionary("Haus", "de", ok_conf_default) is not None
    ok_conf_int = dict(conf, audio_dictionary_cycle_limit=3)
    assert mod.find_in_audio_dictionary("Haus", "de", ok_conf_int) is not None


# ---------------------------------------------------------------------------
# 8. POSIX Piper uses start_new_session=True and os.killpg process-group kill
# ---------------------------------------------------------------------------

def test_posix_piper_uses_start_new_session_and_kills_process_group_on_timeout(tmp_path, monkeypatch):
    mod = _load_cli_module("anki_tts_cli_posix_piper")
    fake_piper = tmp_path / "fake_piper.py"
    fake_piper.write_text("pass\n", encoding="utf-8")
    out_file = tmp_path / "posix_piper.wav"

    popen_kwargs = {}
    killpg_calls = []

    class _PosixHangProc:
        pid = 424242

        def __init__(self, *args, **kwargs):
            popen_kwargs.update(kwargs)
            self.stderr = io.BytesIO(b"")
            self._killed = False

        def poll(self):
            return -9 if self._killed else None

        def kill(self):
            self._killed = True

        def wait(self, timeout=None):
            if not self._killed:
                raise subprocess.TimeoutExpired(cmd="piper", timeout=timeout or 0.1)
            return -9

    real_os = mod.os

    class _PosixOsProxy:
        name = "posix"

        @staticmethod
        def killpg(pid, sig):
            killpg_calls.append((pid, sig))

        def __getattr__(self, item):
            return getattr(real_os, item)

    monkeypatch.setattr(mod, "os", _PosixOsProxy())
    monkeypatch.setattr(mod.signal, "SIGKILL", 9, raising=False)
    monkeypatch.setattr(mod.subprocess, "Popen", _PosixHangProc)

    ok = mod.run_piper_tts(
        "Haus",
        "de",
        str(out_file),
        {
            "piper_python_path": sys.executable,
            "piper_script_path": str(fake_piper),
            "piper_timeout_sec": 0.1,
        },
    )

    assert ok is False
    assert popen_kwargs.get("start_new_session") is True
    assert "creationflags" not in popen_kwargs
    assert killpg_calls == [(424242, 9)]


# ---------------------------------------------------------------------------
# 9. _PATH_PATTERN redacts Windows and POSIX paths containing spaces
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw,expected",
    [
        (
            r"Error at C:\Users\Alice Smith\AppData\Local\clip.wav because locked",
            "Error at [REDACTED_PATH] because locked",
        ),
        (
            r"Error at C:\Program Files\Piper TTS\my voice.onnx failed",
            "Error at [REDACTED_PATH] failed",
        ),
        (
            r'File "C:\Users\Alice Smith\My Cache Folder" not found',
            'File "[REDACTED_PATH]" not found',
        ),
        (
            "OSError: [Errno 13] Permission denied: 'C:\\Users\\Alice Smith\\user cache'",
            "OSError: [Errno 13] Permission denied: '[REDACTED_PATH]'",
        ),
        (
            r"Error at C:/Program Files (x86)/App/model.onnx",
            "Error at [REDACTED_PATH]",
        ),
        (
            "/home/alice/private dir/secret.wav failed",
            "[REDACTED_PATH] failed",
        ),
        (
            "Synthesis error at C:/Users/secret/file.wav, C:/private/clip.wav, and D:\\private\\audio.mp3",
            "Synthesis error at [REDACTED_PATH], [REDACTED_PATH], and [REDACTED_PATH]",
        ),
    ],
)
def test_redact_text_masks_space_containing_windows_and_posix_paths(raw, expected):
    mod = _load_cli_module("anki_tts_cli_path_redact")
    assert mod.redact_text(raw) == expected


# ---------------------------------------------------------------------------
# 10. AST CC <= 7 ceiling on all Phase 3 new and modified helpers
# ---------------------------------------------------------------------------

def test_phase3_tts_cli_helpers_meet_complexity_ceiling():
    tree = ast.parse(CLI_PATH.read_text(encoding="utf-8"))
    targets = {
        "_parse_json_object",
        "load_local_config",
        "_init_local_config",
        "load_config",
        "get_cache_dir",
        "_is_safe_dict_segment",
        "validate_audio_dictionary_cycle_limit",
        "_resolve_audio_dict_folder",
        "_is_within_root",
        "_piper_popen_kwargs",
        "_terminate_posix_process_group",
        "_kill_platform_tree",
        "_kill_proc_tree",
        "_terminate_windows_process_tree",
        "_reap_subprocess",
        "proxy_manager_for",
        "_close_response_socket",
        "_abort_active_refs",
        "_acquire_gtts_worker_slot",
        "_release_gtts_worker_slot",
        "_stream_gtts_fallback",
    }
    measured = {node.name: complexity(node) for node in functions(tree) if node.name in targets}
    assert set(measured) == targets, f"Missing helpers: {sorted(targets - set(measured))}"
    violators = {name: val for name, val in measured.items() if val > 7}
    assert not violators, f"Phase 3 helpers exceed CC <= 7: {violators}"
