"""Canonical native AutoHotkey v2 E5 suite: tray startup, language hotkey, WM_COPYDATA IPC, and SQLite bridge."""
from __future__ import annotations

import base64
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterator
from urllib.request import Request, urlopen

import pytest

from kardenwort_controller import ControllerRequestHandler, ProcessSupervisor, SessionArbiter, _controller_runtime
import kardenwort_desk as desk
from kardenwort_isolation import OFFLINE_MOCK_PORT
from kardenwort_state_runtime import preference_store
from tests.browser_test_server import create_browser_test_server


pytestmark = pytest.mark.ahk

REPO_ROOT = Path(__file__).resolve().parents[2]
AHK_TOKEN = "ahk-canonical-api-token"
ORIGINAL_INI = (
    b"; retain static comment\r\n"
    b"[rendering]\r\n"
    b"highlight_same_lemma = false\r\n"
    b"filter_selected_only = false\r\n"
    b"[unrelated]\r\n"
    b"value = untouched\r\n"
)

BASE_AHK_FUNCTIONS: tuple[str, ...] = (
    "ExtractParentDir",
    "StripIniComment",
    "FormatHttpHost",
    "BuildEndpointBaseUrl",
    "SanitizeDiagnostic",
    "ResolveDeskConfigPath",
    "ResolveControllerEndpoint",
    "InitializeTrayMenu",
    "StartServerProcess",
    "EnsureControllerProcess",
    "CancelPendingRestart",
    "_IsProcessAlive",
    "_FinishRestartStatus",
    "StopStartupReadiness",
    "RetryStartupPreferences",
    "CompleteStartupInitialization",
    "UpdateTrayMenu",
    "UpdateTrayIcon",
    "CreateIconFromText",
    "_ExtractHttpErrorCode",
    "_ExtractConfigEnvelope",
    "_RequireStringPref",
    "_RequireIntPref",
    "_RequireBoolPref",
    "_ParseCommittedLanguageAck",
    "_ParseOptionalSplitGapLimit",
    "LoadCommittedPreferences",
    "EnsureCommittedLanguageReady",
    "ProjectCommittedTheme",
    "SendControllerRequest",
    "CheckServerHealth",
    "RestartServerProcess",
    "PollRestartPortRelease",
    "LoadServerConfig",
    "IsServerConfigError",
    "ShutdownServerHttp",
    "SetLanguage",
    "JSON_Stringify",
)

AHK_HARNESS_HELPERS = r"""
Cleanup(*) {
    global G_ServerPID, G_Startup
    if IsObject(G_Startup)
        G_Startup.Stop()
    if G_ServerPID {
        try ProcessClose(G_ServerPID)
    }
}
Fail(message) {
    FileAppend(message, "*")
    ExitApp(1)
}
Watchdog() {
    global G_CurrentLang, G_ServerStatus, G_Startup
    phase := IsObject(G_Startup) ? G_Startup.phase : "legacy"
    Fail("Native watchdog expired; lang=" G_CurrentLang "; status=" G_ServerStatus "; phase=" phase)
}
MenuLanguage() {
    textBuffer := Buffer(512)
    DllCall("GetMenuStringW", "Ptr", A_TrayMenu.Handle, "UInt", 0, "Ptr", textBuffer, "Int", 256, "UInt", 0x400)
    return StrGet(textBuffer)
}
IconPixels(icon) {
    dc := DllCall("GetDC", "Ptr", 0, "Ptr")
    memory := DllCall("CreateCompatibleDC", "Ptr", dc, "Ptr")
    bitmap := DllCall("CreateCompatibleBitmap", "Ptr", dc, "Int", 16, "Int", 16, "Ptr")
    old := DllCall("SelectObject", "Ptr", memory, "Ptr", bitmap, "Ptr")
    DllCall(
        "DrawIconEx",
        "Ptr", memory, "Int", 0, "Int", 0, "Ptr", icon,
        "Int", 16, "Int", 16, "UInt", 0, "Ptr", 0, "UInt", 3
    )
    pixels := ""
    loop 16 {
        y := A_Index - 1
        loop 16
            pixels .= DllCall("GetPixel", "Ptr", memory, "Int", A_Index - 1, "Int", y, "UInt") ","
    }
    DllCall("SelectObject", "Ptr", memory, "Ptr", old)
    DllCall("DeleteObject", "Ptr", bitmap)
    DllCall("DeleteDC", "Ptr", memory)
    DllCall("ReleaseDC", "Ptr", 0, "Ptr", dc)
    return pixels
}
AssertCommitted(language := "de") {
    global G_CurrentLang, G_CurrentHIcon
    if G_CurrentLang != language || MenuLanguage() != "Current Language: " language
        Fail("Committed menu language mismatch: " MenuLanguage())
    icons := Map("de", {text: "De", bg: 0x8B0000, fg: 0xFFFFFF}, "fr", {text: "Fr", bg: 0x008000, fg: 0xFFFFFF})
    info := icons[language]
    expected := CreateIconFromText(info.text, info.bg, info.fg)
    matches := IconPixels(expected) == IconPixels(G_CurrentHIcon)
    DllCall("DestroyIcon", "Ptr", expected)
    if !matches
        Fail("Tray icon pixels do not match committed language label/color")
}
OpenAdminPanel(*) {
}
OpenServerLogsDir(*) {
}
_ExecuteBrowserLaunch(text, mode, zid) {
    global G_BrowserLaunches, G_CurrentLang
    G_BrowserLaunches.Push("browser|" text "|" mode "|" zid "|" G_CurrentLang)
}
ProcessArgs(args) {
    global G_CurrentLang, G_HandledArgs
    if G_CurrentLang == ""
        Fail("Startup request dispatched with empty language")
    G_HandledArgs.Push(args)
}
KardenMsgBox(message, *) {
    Fail(message)
}
"""

IPC_PORTS_AHK = r"""
ForwardRequest(payload) {
    data := Buffer(3 * A_PtrSize, 0)
    NumPut("Ptr", 1, data, 0)
    NumPut("UInt", (StrLen(payload) + 1) * 2, data, A_PtrSize)
    NumPut("Ptr", StrPtr(payload), data, 2 * A_PtrSize)
    DetectHiddenWindows True
    if SendMessage(0x004A, 0, data.Ptr, , "ahk_id " A_ScriptHwnd) != 1
        throw Error("IPC WM_COPYDATA request was not acknowledged")
}
LaunchDesk(text, mode) {
    global G_OverrideSeqNum, G_OverrideZID, G_OverrideLanguage, G_Launches, G_Startup
    if G_Startup.phase != "ready"
        throw Error("Unready startup dispatched a desk request")
    G_Launches.Push("desk|" text "|" mode "|" G_OverrideSeqNum "|" G_OverrideZID "|" G_OverrideLanguage)
    G_OverrideSeqNum := ""
    G_OverrideZID := ""
    G_OverrideLanguage := ""
    return 0
}
LaunchRestore(target) {
    global G_OverrideSeqNum, G_OverrideZID, G_OverrideLanguage, G_Launches
    G_Launches.Push("restore|" target "|" G_OverrideSeqNum "|" G_OverrideZID "|" G_OverrideLanguage)
    G_OverrideSeqNum := ""
    G_OverrideZID := ""
    G_OverrideLanguage := ""
    return 0
}
LaunchBrowserTab(*) {
    throw Error("Unexpected browser launch during native IPC test")
}
FinishRequests(expected) {
    global G_Launches, G_BufferedArgs, G_Initialized
    if !G_Initialized || G_Launches.Length != expected
        return
    if G_BufferedArgs.Length
        Fail("Ready startup left unprocessed buffered IPC requests")
    AssertCommitted("de")
    for launch in G_Launches
        FileAppend(launch "`n", A_ScriptDir "\requests.txt", "UTF-8-RAW")
    ExitApp(0)
}
"""


@dataclass(frozen=True)
class AhkEnv:
    exe: Path
    native_script: Path
    source: str


@dataclass
class AhkWorld:
    url: str
    port: int
    token: str
    server: Any
    config_file: Path
    tmp_path: Path
    env: AhkEnv


def _extract_ahk_function(source: str, name: str) -> str:
    start = source.index("\n" + name + "(") + 1
    opening = source.index("{", start)
    depth = 1
    quote: str | None = None
    escaped = False
    for index in range(opening + 1, len(source)):
        char = source[index]
        if escaped:
            escaped = False
            continue
        if char == "`":
            escaped = True
            continue
        if quote:
            if char == quote:
                quote = None
            continue
        if char in ('"', "'"):
            quote = char
            continue
        depth += (char == "{") - (char == "}")
        if depth == 0:
            return source[start:index + 1]
    raise AssertionError(f"Could not extract AHK function: {name}")


@contextmanager
def _startup_gate(
    target_url: str,
    ready_fn: Callable[[], bool],
    *,
    config_reply: Callable[[], tuple[int, bytes] | None] | None = None,
    post_reply: Callable[[str, Any, bytes], tuple[int, bytes] | None] | None = None,
) -> Iterator[Any]:
    class GateHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            override = config_reply() if (config_reply and self.path == "/api/v1/config") else None
            if override is not None:
                status, body = override
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body)
                return
            if not ready_fn():
                self.send_response(503)
                self.end_headers()
                return
            req = Request(
                target_url + self.path,
                headers={"X-API-Token": self.headers.get("X-API-Token", "")},
            )
            try:
                resp = urlopen(req, timeout=5)
            except Exception as exc:
                if not hasattr(exc, "code"):
                    raise
                resp = exc
            with resp:
                body = resp.read()
                self.send_response(resp.status)
                self.end_headers()
                self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            if post_reply is not None:
                override = post_reply(self.path, self.headers, raw)
                if override is not None:
                    status, body = override
                    self.send_response(status)
                    self.end_headers()
                    self.wfile.write(body)
                    return
            self.send_response(405)
            self.end_headers()

        def log_message(self, *_args: Any) -> None:
            return

    server = create_browser_test_server(GateHandler)
    server.start()
    try:
        yield server
    finally:
        server.server_close()


def _build_native_harness(
    ahk_env: AhkEnv,
    work_dir: Path,
    port: int,
    body: str,
    *,
    deadline: int = 8000,
    recovery_poll_ms: int | None = None,
    token: str = AHK_TOKEN,
    extra_functions: tuple[str, ...] = (),
    extra_code: str = "",
    replace_process_args: bool = False,
) -> tuple[Path, Path]:
    native_dir = work_dir / "native"
    native_dir.mkdir(parents=True, exist_ok=True)
    source = ahk_env.source

    func_names = list(BASE_AHK_FUNCTIONS) + [fn for fn in extra_functions if fn not in BASE_AHK_FUNCTIONS]
    extracted = "\n".join(_extract_ahk_function(source, name) for name in func_names if f"\n{name}(" in source)

    startup_lib = ahk_env.native_script.parents[1] / "Lib" / "DeskStartup.ahk"
    json_lib = ahk_env.native_script.parents[1] / "Lib" / "JsonParser.ahk"
    definitions = startup_lib.read_text(encoding="utf-8-sig") if startup_lib.exists() else ""
    if json_lib.exists():
        jp_text = re.sub(r"^#Requires[^\r\n]*\r?\n?", "", json_lib.read_text(encoding="utf-8-sig"))
        definitions = definitions + "\n" + jp_text

    marker = native_dir / "launched.txt"
    launcher = native_dir / "owned-controller.py"
    launcher.write_text(
        "import os, threading\n"
        "from pathlib import Path\n"
        "os.close(1)\n"
        "os.close(2)\n"
        f"with Path({str(marker)!r}).open('a') as stream:\n"
        "    stream.write(str(os.getpid()) + '\\n')\n"
        "threading.Event().wait()\n",
        encoding="utf-8",
    )
    (native_dir / "config.ini").write_text(
        "[Languages]\n"
        "de=German\n"
        "fr=French,Fr,0x008000,0xFFFFFF\n"
        "[server]\n"
        "enabled=true\n"
        "host=127.0.0.1\n"
        f"port={port}\n"
        f"controller_port={port}\n"
        f"api_key={token}\n",
        encoding="utf-8",
    )

    recovery_poll_line = (
        f"G_RecoveryPollMs := {recovery_poll_ms}\n" if recovery_poll_ms is not None else ""
    )
    header = f"""#Requires AutoHotkey v2.0
#NoTrayIcon
G_CurrentLang := ""
G_DefaultLanguage := ""
G_CurrentHIcon := 0
langCodes := []
langNames := Map()
langInfo := Map()
G_ServerEnabled := true
G_ServerPID := 0
G_ServerHost := "127.0.0.1"
G_ServerPort := {port}
G_ControllerPort := {port}
G_ServerApiKey := "{token}"
G_ServerStatus := "Offline"
G_DeskPythonPath := "{sys.executable}"
G_DeskScriptPath := "{launcher}"
G_Startup := 0
G_StartupGen := 0
G_RestartTimer := 0
G_RestartTimerGen := 0
G_RenderJsonMaxBytes := 67108864
G_LastControllerError := ""
G_DeliveryMode := "container"
G_WebTabMode := "container"
G_PendingBrowserLaunches := []
G_BrowserLaunches := []
G_StartupTimeoutMs := {deadline}
G_StartupPollMs := 30
{recovery_poll_line}G_Initialized := false
G_BufferedArgs := [["queued-request"]]
G_HandledArgs := []
G_Theme := "dark"
G_DefaultZoom := 100
G_AutoUpdate := 0
G_AutoSave := 0
G_AutoSaveOnClose := 0
G_GuiBgColor := ""
G_GuiTextColor := ""
G_DwmDark := 1
OnExit(Cleanup)
SetTimer(Watchdog, -15000)
try {{
{body}
}} catch as err {{
    Fail(err.Message)
}}
"""
    helpers_text = AHK_HARNESS_HELPERS
    if replace_process_args:
        helpers_text = helpers_text.replace(
            _extract_ahk_function("\n" + helpers_text, "ProcessArgs"),
            _extract_ahk_function(source, "ProcessArgs"),
        )
    content = header + helpers_text + extracted + "\n" + definitions + "\n" + extra_code
    script = native_dir / "harness.ahk"
    script.write_text(content, encoding="utf-8")
    return script, marker


def _run_ahk(ahk_exe: Path, script_path: Path, args: tuple[str, ...] = ()) -> None:
    result = subprocess.run(
        [str(ahk_exe), "/ErrorStdOut", str(script_path), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.fixture(scope="module")
def ahk_env() -> AhkEnv:
    exe_raw = desk.get_ahk_executable()
    if not exe_raw or not Path(exe_raw).is_file():
        pytest.skip("AutoHotkey64 v2 executable is unavailable on this machine.")
    native_root = Path(
        os.environ.get("KARDENWORT_NATIVE_REPO", Path(__file__).resolve().parents[3] / "20240411110510-autohotkey")
    )
    native_script = native_root / "kardenwort-window" / "kardenwort-window.ahk"
    if not native_script.is_file():
        pytest.skip(f"Native AutoHotkey script not found: {native_script}")
    return AhkEnv(
        exe=Path(exe_raw),
        native_script=native_script,
        source=native_script.read_text(encoding="utf-8-sig"),
    )


@pytest.fixture
def ahk_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ahk_env: AhkEnv) -> Iterator[AhkWorld]:
    """Isolated ephemeral controller + SQLite DB with live desktop tray spawning strictly disabled."""
    monkeypatch.delenv("KARDENWORT_NATIVE_REPO", raising=False)
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "ahk.db"
    base_cfg_path = REPO_ROOT / "config.ini"
    if not base_cfg_path.is_file():
        base_cfg_path = REPO_ROOT / "config.ini.template"
    config, paths, goldendict, _ = desk.load_config(base_cfg_path)
    if config.has_section("environment"):
        for key in list(config["environment"].keys()):
            if key in paths:
                config.set("environment", key, str(paths[key]))
    config.set("environment", "kardenwort_workspace", str(tmp_path))
    offline_url = f"http://127.0.0.1:{OFFLINE_MOCK_PORT}"
    config.read_dict(
        {
            "storage": {"backend": "sqlite", "sqlite_db_path": str(db_path)},
            "project_structure": {"generated_results_dir": str(results_dir)},
            "rendering": {"highlight_same_lemma": "false", "filter_selected_only": "false"},
            "server": {"enabled": "true", "host": "127.0.0.1", "api_key": AHK_TOKEN, "update_delivery": "controller"},
            "services": {
                "spacy_server_url": offline_url,
                "translation_server_url": offline_url,
                "intellifiller_server_url": offline_url,
                "anki_connect_url": offline_url,
            },
            "wordfill": {"enabled": "false"},
            "classification": {"enabled": "false"},
        }
    )
    paths.update(
        base_dir=tmp_path,
        kardenwort_workspace=tmp_path,
        results_dir=results_dir,
        generated_results_dir=results_dir,
        sqlite_db_path=db_path,
        storage_backend="sqlite",
    )
    static_ini = tmp_path / "config.ini"
    static_ini.write_bytes(ORIGINAL_INI)

    with _controller_runtime(create_browser_test_server(ControllerRequestHandler)) as server:
        port = server.server_port
        config.set("server", "port", str(port))
        config.set("server", "controller_port", str(port))
        goldendict = dict(goldendict, server_enabled=True, server_port=port, server_api_key=AHK_TOKEN)
        server.config = config
        server.resolved_paths = paths
        server.goldendict = goldendict
        server.api_key = AHK_TOKEN
        server.ui_cfg = desk.resolve_ui_config(config)
        server.seq_counter = 0
        server.seq_lock = threading.Lock()
        server.start_time = time.time()
        arbiter = SessionArbiter(config, paths, wordfill_cfg={"enabled": False})
        arbiter.goldendict = goldendict
        server.arbiter = arbiter
        server.supervisor = ProcessSupervisor(config, paths, enabled=False)
        server.start()
        yield AhkWorld(
            url=f"http://127.0.0.1:{port}",
            port=port,
            token=AHK_TOKEN,
            server=server,
            config_file=static_ini,
            tmp_path=tmp_path,
            env=ahk_env,
        )


@pytest.mark.parametrize("readiness", ["warm", "cold"])
def test_ahk_tray_startup_warm_and_cold_projects_committed_menu_and_icon(
    ahk_world: AhkWorld,
    readiness: str,
) -> None:
    """Warm startup reuses controller without duplicate spawn; cold spawns once and projects icon/menu."""
    store = preference_store(ahk_world.server.config, ahk_world.server.resolved_paths)
    store.set("default_language", "de")
    before_ini = ahk_world.config_file.read_bytes(), ahk_world.config_file.stat().st_mtime_ns
    marker = ahk_world.tmp_path / "native" / "launched.txt"

    def ready() -> bool:
        return True if readiness == "warm" else marker.exists()

    with _startup_gate(ahk_world.url, ready) as gate:
        script, marker = _build_native_harness(
            ahk_world.env,
            ahk_world.tmp_path,
            gate.server_port,
            """
InitializeTrayMenu()
StartServerProcess()
SetTimer(CheckReady, 20)
CheckReady() {
    global G_CurrentLang, G_HandledArgs, G_Startup
    if G_CurrentLang != "de"
        return
    if IsObject(G_Startup) && G_HandledArgs.Length != 1
        return
    AssertCommitted("de")
    ExitApp(0)
}
""",
        )
        _run_ahk(ahk_world.env.exe, script)

    assert marker.exists() is (readiness == "cold")
    if readiness == "cold":
        assert len(marker.read_text(encoding="utf-8").splitlines()) == 1
    assert (ahk_world.config_file.read_bytes(), ahk_world.config_file.stat().st_mtime_ns) == before_ini


@pytest.mark.parametrize("failure", ["offline", "auth", "malformed"])
def test_ahk_tray_startup_failure_and_explicit_retry_recovery(
    ahk_world: AhkWorld,
    failure: str,
) -> None:
    """Failed startup exposes explicit Unavailable tray state and recovers cleanly on RetryStartupPreferences."""
    store = preference_store(ahk_world.server.config, ahk_world.server.resolved_paths)
    store.set("default_language", "de")
    failure_flag = ahk_world.tmp_path / "native" / "failure.txt"
    failure_flag.parent.mkdir(parents=True, exist_ok=True)
    failure_flag.touch()

    def config_reply() -> tuple[int, bytes] | None:
        if not failure_flag.exists():
            return None
        return {"auth": (403, b"{}"), "malformed": (200, b'{"invalid":true}')}.get(failure)

    with _startup_gate(
        ahk_world.url,
        lambda: failure != "offline" or not failure_flag.exists(),
        config_reply=config_reply,
    ) as gate:
        script, _ = _build_native_harness(
            ahk_world.env,
            ahk_world.tmp_path,
            gate.server_port,
            """
stage := "failure"
InitializeTrayMenu()
StartServerProcess()
SetTimer(CheckFailureAndRetry, 20)
CheckFailureAndRetry() {
    global G_Startup, G_CurrentLang, G_ServerStatus, stage
    if stage == "failure" && G_Startup.phase == "failed" {
        if G_CurrentLang != "" || G_ServerStatus == "Running"
            Fail("Failed startup projected fabricated language or Running status")
        if MenuLanguage() != "Current Language: Unavailable"
            Fail("Failed startup did not show explicit Unavailable menu label: " MenuLanguage())
        FileDelete(A_ScriptDir "\\failure.txt")
        stage := "retry"
        RetryStartupPreferences()
        return
    }
    if stage == "retry" && G_Startup.phase == "ready" {
        AssertCommitted("de")
        ExitApp(0)
    }
}
""",
            deadline=400,
        )
        _run_ahk(ahk_world.env.exe, script)

    assert store.get("default_language") == "de"


def test_ahk_language_hotkey_failure_aborts_capture_without_stale_language_or_render(
    ahk_world: AhkWorld,
) -> None:
    """Language hotkey failure aborts capture with zero stale render; valid token commits fr to SQLite."""
    store = preference_store(ahk_world.server.config, ahk_world.server.resolved_paths)
    store.set("default_language", "de")
    render_calls: list[str] = []

    def handle_post(path: str, headers: Any, raw: bytes) -> tuple[int, bytes] | None:
        if path == "/api/v1/render":
            render_calls.append(raw.decode("utf-8"))
            return 200, b'{"html_b64":"b2s="}'
        if path == "/api/v1/set-language":
            if headers.get("X-API-Token") != AHK_TOKEN:
                return 403, b"{}"
            body = json.loads(raw.decode("utf-8"))
            store.set("default_language", body["language"])
            return 200, json.dumps({"ok": True, "language": body["language"]}).encode("utf-8")
        return None

    stubs = """
SmartCopy(*) {
    global G_SmartCopyCalls
    G_SmartCopyCalls += 1
    A_Clipboard := "Haus"
    return true
}
LaunchKardenwortWindow(*) {
    global G_LaunchCalls
    G_LaunchCalls += 1
    return 0
}
LaunchBrowserTab(*) {
    global G_LaunchCalls
    G_LaunchCalls += 1
    return 0
}
TrayTip(*) {
}
"""
    with _startup_gate(ahk_world.url, lambda: True, post_reply=handle_post) as gate:
        script, _ = _build_native_harness(
            ahk_world.env,
            ahk_world.tmp_path,
            gate.server_port,
            f"""
G_PressCount := 0
G_CapturedText := ""
G_TapSingleMode := "single"
G_TapDoubleMode := "multi"
G_MultiTapTimeout := 50
G_LaunchInBrowser := 0
G_SplitGapLimit := 60
G_WindowCount := 0
G_SmartCopyCalls := 0
G_LaunchCalls := 0
G_CurrentLang := "de"
G_DefaultLanguage := "de"
G_ServerApiKey := "wrong-token"
if TriggerLanguageCapture("fr") || G_CurrentLang != "de" || G_SmartCopyCalls != 0
    Fail("Language failure did not abort capture or mutated active language")
G_CurrentLang := ""
outB64 := "", errJSON := ""
if FetchHtmlViaHttp("", "20261215091000", "single", "Haus", "", 1, false, &outB64, &errJSON) != 1
    Fail("FetchHtmlViaHttp accepted empty language")
G_ServerApiKey := "{AHK_TOKEN}"
if !TriggerLanguageCapture("fr") || G_CurrentLang != "fr" || G_SmartCopyCalls != 1
    Fail("Valid TriggerLanguageCapture did not commit fr and trigger capture")
ExitApp(0)
""",
            extra_functions=("TriggerLanguageCapture", "TriggerSmartAction", "HandleSmartAction", "FetchHtmlViaHttp"),
            extra_code=stubs,
        )
        _run_ahk(ahk_world.env.exe, script)

    assert render_calls == []
    assert store.get("default_language") == "fr"


def test_ahk_ipc_wm_copydata_buffers_across_failure_and_preserves_parser_boundaries(
    ahk_world: AhkWorld,
) -> None:
    """WM_COPYDATA IPC holds requests across startup failure and drains FIFO with isolated flags on retry."""
    store = preference_store(ahk_world.server.config, ahk_world.server.resolved_paths)
    store.set("default_language", "de")
    before_ini = ahk_world.config_file.read_bytes()

    with _startup_gate(ahk_world.url, lambda: True, config_reply=lambda: (403, b"{}")) as rejected:
        script, _ = _build_native_harness(
            ahk_world.env,
            ahk_world.tmp_path,
            rejected.server_port,
            f"""
G_BufferedArgs := []
G_LaunchInBrowser := 0
G_OverrideSeqNum := ""
G_OverrideZID := ""
G_OverrideLanguage := ""
G_Launches := []
OnMessage(0x004A, Receive_WM_COPYDATA)
if (A_Args.Length > 0)
    G_BufferedArgs.Push(A_Args)
ForwardRequest("--set-language`nde`n--seq-num`n7`n--zid`n20261215091002`n--language`nfr`n--restore`nowned restore")
ForwardRequest("--desk`nindependent request")
InitializeTrayMenu()
StartServerProcess()
old := G_Startup
stage := "failure"
SetTimer(CheckRetry, 20)
CheckRetry() {{
    global G_Startup, G_ControllerPort, G_Launches, G_Initialized, old, stage
    if stage == "failure" && G_Startup.phase == "failed" {{
        if G_Launches.Length != 0
            Fail("Failed startup dispatched buffered IPC requests prematurely")
        stage := "retry"
        G_ControllerPort := {ahk_world.port}
        RetryStartupPreferences()
        return
    }}
    if stage == "retry" && G_Initialized {{
        old.NotifyReady()
        FinishRequests(3)
    }}
}}
""",
            deadline=400,
            extra_functions=("Receive_WM_COPYDATA", "ExtractZidFromPath", "UrlEncodeComponent", "BuildDeskBrowserUrl"),
            extra_code=IPC_PORTS_AHK,
            replace_process_args=True,
        )
        _run_ahk(
            ahk_world.env.exe,
            script,
            args=(
                "--text-mode",
                "single",
                "--seq-num",
                "4",
                "--zid",
                "20261215091001",
                "--language",
                "de",
                "--desk",
                "initial text",
            ),
        )

    observed = (script.parent / "requests.txt").read_text(encoding="utf-8").splitlines()
    assert observed == [
        "desk|initial text|single|4|20261215091001|de",
        "restore|owned restore|7|20261215091002|fr",
        "desk|independent request|multi|||",
    ]
    assert ahk_world.config_file.read_bytes() == before_ini


def test_ahk_native_sqlite_preference_bridge_commits_without_ini_fallback(
    ahk_world: AhkWorld,
) -> None:
    """Native SetLanguage commits to real SQLite over HTTP, fails closed on bad token, and has zero INI fallback."""
    store = preference_store(ahk_world.server.config, ahk_world.server.resolved_paths)
    before_ini = ahk_world.config_file.read_bytes(), ahk_world.config_file.stat().st_mtime_ns
    proof_path = ahk_world.tmp_path / "native-bridge-proof.txt"

    script, _ = _build_native_harness(
        ahk_world.env,
        ahk_world.tmp_path,
        ahk_world.port,
        """
G_CurrentLang := "en"
G_DefaultLanguage := "en"
G_ServerStatus := "Running"
if !SetLanguage("fr") || G_CurrentLang != "fr"
    Fail("Committed language was not projected")
G_ServerApiKey := "invalid-token"
if SetLanguage("de") || G_CurrentLang != "fr"
    Fail("Failed SetLanguage projected or fell back to INI")
FileAppend("verified", A_Args[1], "UTF-8-RAW")
ExitApp(0)
""",
    )
    _run_ahk(ahk_world.env.exe, script, args=(str(proof_path),))

    assert proof_path.read_text(encoding="utf-8") == "verified"
    assert store.get("default_language") == "fr"
    assert (ahk_world.config_file.read_bytes(), ahk_world.config_file.stat().st_mtime_ns) == before_ini
    assert "IniRead" not in _extract_ahk_function(ahk_world.env.source, "LoadCommittedPreferences")
    assert "PersistIniLanguage" not in _extract_ahk_function(ahk_world.env.source, "SetLanguage")


def test_ahk_load_server_config_resolves_external_secrets_store(
    ahk_world: AhkWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Step 7.5 Task 1.2: AHK LoadServerConfig resolves [server] api_key from external secrets.ini."""
    ext_secrets = ahk_world.tmp_path / "ahk-external-secrets.ini"
    ext_secrets.write_text(
        "; external secrets store for AHK test\n"
        "[server]\n"
        f"api_key = {ahk_world.token}\n",
        encoding="utf-8",
    )
    proof_path = ahk_world.tmp_path / "ahk-secrets-proof.txt"

    # Case 1: Empty [server] api_key in config.ini resolved via KARDENWORT_SECRETS_FILE
    monkeypatch.setenv("KARDENWORT_SECRETS_FILE", str(ext_secrets))
    script, _ = _build_native_harness(
        ahk_world.env,
        ahk_world.tmp_path / "case_env",
        ahk_world.port,
        """
G_ServerApiKey := ""
LoadServerConfig()
if (G_ServerApiKey == "")
    Fail("LoadServerConfig failed to resolve external api_key via KARDENWORT_SECRETS_FILE")
if !SetLanguage("fr")
    Fail("AHK controller auth failed using external secrets store token")
FileAppend("env-ok", A_Args[1], "UTF-8-RAW")
ExitApp(0)
""",
        token="",
    )
    _run_ahk(ahk_world.env.exe, script, args=(str(proof_path),))
    assert proof_path.read_text(encoding="utf-8") == "env-ok"

    # Case 2: Empty [server] api_key resolved via relative [secrets] secrets_file when env overrides absent
    monkeypatch.delenv("KARDENWORT_SECRETS_FILE", raising=False)
    monkeypatch.delenv("KARDENWORT_HOME", raising=False)
    case_cfg_dir = ahk_world.tmp_path / "case_cfg"
    script2, _ = _build_native_harness(
        ahk_world.env,
        case_cfg_dir,
        ahk_world.port,
        """
G_ServerApiKey := ""
LoadServerConfig()
if (G_ServerApiKey == "")
    Fail("LoadServerConfig failed to resolve relative [secrets] secrets_file")
if !SetLanguage("de")
    Fail("AHK controller auth failed using relative [secrets] secrets_file token")
FileAppend("cfg-ok", A_Args[1], "UTF-8-RAW")
ExitApp(0)
""",
        token="",
    )
    native_dir = script2.parent
    (native_dir / "rel-secrets.ini").write_text(
        f"; relative secrets\n[server]\napi_key = {ahk_world.token}\n",
        encoding="utf-8",
    )
    cfg_ini = native_dir / "config.ini"
    cfg_ini.write_text(
        cfg_ini.read_text(encoding="utf-8") + "\n[secrets]\nsecrets_file = ./rel-secrets.ini\n",
        encoding="utf-8",
    )
    proof_path2 = ahk_world.tmp_path / "ahk-secrets-proof2.txt"
    _run_ahk(ahk_world.env.exe, script2, args=(str(proof_path2),))
    assert proof_path2.read_text(encoding="utf-8") == "cfg-ok"


def test_ahk_launch_in_browser_false_and_hotkey_routing_against_live_controller(
    ahk_world: AhkWorld,
) -> None:
    """Step 7.5 Task 5.3: launch_in_browser=false routes natively and hotkey triggers hit live controller."""
    store = preference_store(ahk_world.server.config, ahk_world.server.resolved_paths)
    store.set("default_language", "fr")
    proof_path = ahk_world.tmp_path / "ahk-hotkey-proof.txt"

    script, _ = _build_native_harness(
        ahk_world.env,
        ahk_world.tmp_path / "hotkey_routing",
        ahk_world.port,
        """
G_CurrentLang := "fr"
G_DefaultLanguage := "fr"
G_ServerStatus := "Running"
G_LaunchInBrowser := 0
G_TapSingleMode := "single"
G_TapDoubleMode := "multi"
G_MultiTapTimeout := 50
G_PressCount := 0
G_CapturedText := ""
G_NativeLog := []
G_BrowserLog := []

if !TriggerLanguageCapture("de")
    Fail("TriggerLanguageCapture(de) failed against live controller")
if G_CurrentLang != "de"
    Fail("TriggerLanguageCapture(de) did not commit G_CurrentLang=de")

; Double-tap smart action with launch_in_browser=false MUST route to LaunchKardenwortWindow (never LaunchBrowserTab)
G_PressCount := 2
G_CapturedText := "Das Haus ist alt."
if !HandleSmartAction()
    Fail("HandleSmartAction() returned false with G_LaunchInBrowser=0")
if G_BrowserLog.Length != 0
    Fail("launch_in_browser=false unexpectedly invoked LaunchBrowserTab")
if G_NativeLog.Length != 1 || G_NativeLog[1] != "Das Haus ist alt.|multi"
    Fail("Unexpected native launch record: " (G_NativeLog.Length ? G_NativeLog[1] : "<empty>"))

; With launch_in_browser=1, single-tap routes to LaunchBrowserTab
G_LaunchInBrowser := 1
G_PressCount := 1
G_CapturedText := "Der Baum."
if !HandleSmartAction()
    Fail("HandleSmartAction() returned false with G_LaunchInBrowser=1")
if G_BrowserLog.Length != 1 || G_BrowserLog[1] != "Der Baum.|single"
    Fail("Unexpected browser launch record: " (G_BrowserLog.Length ? G_BrowserLog[1] : "<empty>"))

FileAppend("hotkey-ok", A_Args[1], "UTF-8-RAW")
ExitApp(0)
""",
        extra_functions=("HandleSmartAction", "TriggerLanguageCapture"),
        extra_code="""
TriggerSmartAction() {
    return true
}
LaunchKardenwortWindow(text, textMode) {
    global G_NativeLog
    G_NativeLog.Push(text "|" textMode)
    return true
}
LaunchBrowserTab(text, textMode, zid := "") {
    global G_BrowserLog
    G_BrowserLog.Push(text "|" textMode)
    return true
}
""",
    )
    _run_ahk(ahk_world.env.exe, script, args=(str(proof_path),))
    assert proof_path.read_text(encoding="utf-8") == "hotkey-ok"
    assert store.get("default_language") == "de"


@contextmanager
def _exclusive_windows_file_lock(path: Path) -> Iterator[None]:
    """Open path exclusively on Windows (dwShareMode=0) so another process cannot read it."""
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateFileW.restype = ctypes.c_void_p
    handle = kernel32.CreateFileW(
        str(path),
        0x80000000,  # GENERIC_READ
        0,           # dwShareMode = 0 (exclusive)
        None,
        3,           # OPEN_EXISTING
        0x80,        # FILE_ATTRIBUTE_NORMAL
        None,
    )
    invalid_handle = ctypes.c_void_p(-1).value
    assert handle not in (None, invalid_handle), f"Failed to acquire exclusive lock on {path}"
    try:
        yield
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


def test_ahk_load_server_config_secrets_parity_semicolon_directory_fail_fast_and_enabled_default(
    ahk_world: AhkWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Step 7.6 Task 1.5: AHK LoadServerConfig preserves ';', rejects dirs/bad files, defaults enabled=true."""
    semicolon_secret = "sec;part1;part2=xyz"

    def _run_load_probe(
        case_name: str,
        *,
        cfg_text: str,
        env_updates: dict[str, str | None],
    ) -> dict[str, str]:
        for key in ("KARDENWORT_SECRETS_FILE", "KARDENWORT_HOME", "USERPROFILE"):
            if key in env_updates:
                val = env_updates[key]
                if val is None:
                    monkeypatch.delenv(key, raising=False)
                else:
                    monkeypatch.setenv(key, val)
        case_dir = ahk_world.tmp_path / case_name
        out_path = case_dir / "probe-out.json"
        script, _ = _build_native_harness(
            ahk_world.env,
            case_dir,
            ahk_world.port,
            """
G_ServerEnabled := false
G_ServerApiKey := "stale"
G_LastControllerError := "stale"
G_ServerStatus := "stale"
LoadServerConfig()
payload := '{"enabled":' JSON_Stringify(G_ServerEnabled ? "1" : "0")
    . ',"api_key":' JSON_Stringify(G_ServerApiKey)
    . ',"error":' JSON_Stringify(G_LastControllerError)
    . ',"status":' JSON_Stringify(G_ServerStatus) '}'
FileAppend(payload, A_Args[1], "UTF-8-RAW")
ExitApp(0)
""",
            token="",
        )
        (script.parent / "config.ini").write_text(cfg_text, encoding="utf-8")
        _run_ahk(ahk_world.env.exe, script, args=(str(out_path),))
        return json.loads(out_path.read_text(encoding="utf-8"))

    # 1a. Semicolon secret preserved verbatim from UTF-8-with-BOM external secrets.ini
    bom_secrets = ahk_world.tmp_path / "bom-semicolon-secrets.ini"
    bom_secrets.write_text(f"[server]\napi_key = {semicolon_secret}\n", encoding="utf-8-sig")
    res_ext = _run_load_probe(
        "case_semicolon_ext",
        cfg_text="[server]\nhost=127.0.0.1\nport=18335\napi_key =\n",
        env_updates={"KARDENWORT_SECRETS_FILE": str(bom_secrets), "KARDENWORT_HOME": None},
    )
    assert res_ext["api_key"] == semicolon_secret
    assert res_ext["error"] == ""
    assert res_ext["enabled"] == "1"
    assert res_ext["status"] == "Offline"

    # 1b. Semicolon secret preserved verbatim from inline config.ini (no StripIniComment)
    res_inline = _run_load_probe(
        "case_semicolon_inline",
        cfg_text=f"[server]\nenabled=true\nhost=127.0.0.1\nport=18335\napi_key = {semicolon_secret}\n",
        env_updates={"KARDENWORT_SECRETS_FILE": None, "KARDENWORT_HOME": None},
    )
    assert res_inline["api_key"] == semicolon_secret
    assert res_inline["error"] == ""

    # 2. Directory targets (bare "~" and explicit directory) rejected via FileExist("D") without IniRead
    fake_home = ahk_world.tmp_path / "fake_home"
    fake_home.mkdir()
    for case_name, target_spec in (
        ("case_tilde_dir", "~"),
        ("case_explicit_dir", str(fake_home)),
    ):
        res_dir = _run_load_probe(
            case_name,
            cfg_text="[server]\nenabled=true\napi_key =\n",
            env_updates={
                "USERPROFILE": str(fake_home),
                "KARDENWORT_SECRETS_FILE": target_spec,
                "KARDENWORT_HOME": None,
            },
        )
        assert res_dir["api_key"] == ""
        assert "directory" in res_dir["error"].lower(), res_dir
        assert res_dir["status"] == "Config error"

    # 3. Missing explicit overrides fail fast with explicit diagnostic
    missing_file = ahk_world.tmp_path / "does-not-exist.ini"
    res_missing_env = _run_load_probe(
        "case_missing_env_file",
        cfg_text="[server]\nenabled=true\napi_key =\n",
        env_updates={"KARDENWORT_SECRETS_FILE": str(missing_file), "KARDENWORT_HOME": None},
    )
    assert res_missing_env["api_key"] == ""
    assert "not found" in res_missing_env["error"].lower(), res_missing_env
    assert res_missing_env["status"] == "Config error"

    res_missing_home = _run_load_probe(
        "case_missing_env_home",
        cfg_text="[server]\nenabled=true\napi_key =\n",
        env_updates={"KARDENWORT_SECRETS_FILE": None, "KARDENWORT_HOME": str(ahk_world.tmp_path / "no-such-home")},
    )
    assert res_missing_home["api_key"] == ""
    assert "not found" in res_missing_home["error"].lower(), res_missing_home
    assert res_missing_home["status"] == "Config error"

    res_missing_cfg = _run_load_probe(
        "case_missing_cfg_override",
        cfg_text="[server]\nenabled=true\napi_key =\n[secrets]\nsecrets_file = ./missing-secrets.ini\n",
        env_updates={"KARDENWORT_SECRETS_FILE": None, "KARDENWORT_HOME": None},
    )
    assert res_missing_cfg["api_key"] == ""
    assert "not found" in res_missing_cfg["error"].lower(), res_missing_cfg
    assert res_missing_cfg["status"] == "Config error"

    # 4. Malformed secrets.ini fails fast without leaking raw secret line
    malformed_path = ahk_world.tmp_path / "malformed-ahk.ini"
    leak_marker = "AHK_RAW_SECRET_LEAK_GUARD_9988"
    malformed_path.write_text(f"not_a_section = {leak_marker}\n", encoding="utf-8")
    res_malformed = _run_load_probe(
        "case_malformed_ini",
        cfg_text="[server]\nenabled=true\napi_key =\n",
        env_updates={"KARDENWORT_SECRETS_FILE": str(malformed_path), "KARDENWORT_HOME": None},
    )
    assert res_malformed["api_key"] == ""
    assert "malformed" in res_malformed["error"].lower(), res_malformed
    assert leak_marker not in res_malformed["error"]
    assert res_malformed["status"] == "Config error"

    # 5. Unreadable/locked secrets.ini fails fast with explicit diagnostic
    locked_path = ahk_world.tmp_path / "locked-secrets.ini"
    locked_path.write_text("[server]\napi_key = locked-secret\n", encoding="utf-8")
    with _exclusive_windows_file_lock(locked_path):
        res_locked = _run_load_probe(
            "case_locked_ini",
            cfg_text="[server]\nenabled=true\napi_key =\n",
            env_updates={"KARDENWORT_SECRETS_FILE": str(locked_path), "KARDENWORT_HOME": None},
        )
    assert res_locked["api_key"] == ""
    assert "failed to read" in res_locked["error"].lower(), res_locked
    assert res_locked["status"] == "Config error"

    # 6. Missing [server] enabled defaults to true (Owner Item 11A); explicit false disables
    res_default_enabled = _run_load_probe(
        "case_default_enabled_true",
        cfg_text="[server]\nhost=127.0.0.1\nport=18335\napi_key =\n",
        env_updates={
            "USERPROFILE": str(fake_home),
            "KARDENWORT_SECRETS_FILE": None,
            "KARDENWORT_HOME": None,
        },
    )
    assert res_default_enabled["enabled"] == "1"
    assert res_default_enabled["api_key"] == ""
    assert res_default_enabled["error"] == ""
    assert res_default_enabled["status"] == "Offline"

    res_explicit_disabled = _run_load_probe(
        "case_explicit_disabled",
        cfg_text="[server]\nenabled=false\nhost=127.0.0.1\nport=18335\napi_key =\n",
        env_updates={
            "USERPROFILE": str(fake_home),
            "KARDENWORT_SECRETS_FILE": None,
            "KARDENWORT_HOME": None,
        },
    )
    assert res_explicit_disabled["enabled"] == "0"
    assert res_explicit_disabled["status"] == "Disabled"

    # 7. Step 7.13 Task 2.4: Reject ~user/... paths, fail fast on explicit default-equivalent path, accept ':' delimiter
    for tilde_case, bad_tilde in (("case_named_tilde_file", "~alice/secrets.ini"), ("case_named_tilde_bare", "~bob")):
        res_tilde = _run_load_probe(
            tilde_case,
            cfg_text=f"[server]\nenabled=true\napi_key =\n[secrets]\nsecrets_file = {bad_tilde}\n",
            env_updates={"USERPROFILE": str(fake_home), "KARDENWORT_SECRETS_FILE": None, "KARDENWORT_HOME": None},
        )
        assert res_tilde["api_key"] == ""
        assert "named-user tilde" in res_tilde["error"].lower(), res_tilde
        assert res_tilde["status"] == "Config error"

    explicit_default_abs = fake_home / ".kardenwort" / "secrets.ini"
    res_explicit_default = _run_load_probe(
        "case_explicit_abs_default_missing",
        cfg_text=f"[server]\nenabled=true\napi_key =\n[secrets]\nsecrets_file = {explicit_default_abs}\n",
        env_updates={"USERPROFILE": str(fake_home), "KARDENWORT_SECRETS_FILE": None, "KARDENWORT_HOME": None},
    )
    assert res_explicit_default["api_key"] == ""
    assert "not found" in res_explicit_default["error"].lower(), res_explicit_default
    assert res_explicit_default["status"] == "Config error"

    colon_secrets = ahk_world.tmp_path / "colon-secrets.ini"
    colon_secret_val = "colon;secret=val:123"
    colon_secrets.write_text(f"[server]\napi_key: {colon_secret_val}\n", encoding="utf-8")
    res_colon = _run_load_probe(
        "case_colon_delimiter",
        cfg_text="[server]\nenabled=true\napi_key =\n",
        env_updates={"KARDENWORT_SECRETS_FILE": str(colon_secrets), "KARDENWORT_HOME": None},
    )
    assert res_colon["api_key"] == colon_secret_val
    assert res_colon["error"] == ""
    assert res_colon["status"] == "Offline"


def test_ahk_start_server_process_preserves_config_error_and_recovers_on_retry(
    ahk_world: AhkWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Step 7.13 Task 2.4: StartServerProcess keeps Config error without spawn/30s wait; Retry reloads secrets."""
    store = preference_store(ahk_world.server.config, ahk_world.server.resolved_paths)
    store.set("default_language", "de")

    # Point to an initially missing explicit secrets file; verify StartServerProcess fails fast with zero spawn
    secrets_target = ahk_world.tmp_path / "recoverable-secrets.ini"
    monkeypatch.setenv("KARDENWORT_SECRETS_FILE", str(secrets_target))
    monkeypatch.delenv("KARDENWORT_HOME", raising=False)

    out_path = ahk_world.tmp_path / "start-config-error-proof.json"
    script, marker = _build_native_harness(
        ahk_world.env,
        ahk_world.tmp_path / "config_error_startup",
        ahk_world.port,
        f"""
t0 := DllCall("GetTickCount64", "UInt64")
InitializeTrayMenu()
LoadServerConfig()
if (G_ServerStatus != "Config error" || G_LastControllerError == "")
    Fail("LoadServerConfig did not enter Config error state: " G_ServerStatus " | " G_LastControllerError)
initialErr := G_LastControllerError
StartServerProcess()
elapsed := DllCall("GetTickCount64", "UInt64") - t0
if (!IsObject(G_Startup) || G_Startup.phase != "failed")
    Fail("StartServerProcess did not mark startup failed on Config error")
if (G_ServerStatus != "Config error")
    Fail("StartServerProcess clobbered Config error status to: " G_ServerStatus)
if (G_LastControllerError != initialErr)
    Fail("StartServerProcess lost G_LastControllerError diagnostic")
if (G_ServerPID != 0)
    Fail("StartServerProcess spawned controller PID under Config error: " G_ServerPID)
if (elapsed >= 5000)
    Fail("StartServerProcess blocked instead of failing fast: " elapsed "ms")

; Now fix secrets.ini using ':' delimiter and invoke RetryStartupPreferences() to verify live recovery
FileAppend("[server]`napi_key: {ahk_world.token}`n", "{secrets_target}", "UTF-8-RAW")
RetryStartupPreferences()
SetTimer(CheckRecovered, 20)
CheckRecovered() {{
    global G_Startup, G_ServerStatus, G_LastControllerError, elapsed, initialErr
    if (IsObject(G_Startup) && G_Startup.phase == "ready") {{
        payload := '{{"elapsed_ms":' elapsed
            . ',"initial_error":' JSON_Stringify(initialErr)
            . ',"final_status":' JSON_Stringify(G_ServerStatus)
            . ',"final_error":' JSON_Stringify(G_LastControllerError) '}}'
        FileAppend(payload, A_Args[1], "UTF-8-RAW")
        ExitApp(0)
    }}
}}
""",
        deadline=30000,
        token="",
    )
    _run_ahk(ahk_world.env.exe, script, args=(str(out_path),))
    result = json.loads(out_path.read_text(encoding="utf-8"))
    assert result["elapsed_ms"] < 5000
    assert "not found" in result["initial_error"].lower()
    assert result["final_status"] == "Running"
    assert result["final_error"] == ""
    assert not marker.exists()


def test_ahk_transient_startup_deadline_auto_recovers_and_drains_ipc(
    ahk_world: AhkWorld,
) -> None:
    """Transient startup timeout surfaces Unavailable/'?' first, then auto-recovers and drains IPC FIFO."""
    store = preference_store(ahk_world.server.config, ahk_world.server.resolved_paths)
    store.set("default_language", "de")
    before_ini = ahk_world.config_file.read_bytes()
    unavailable_flag = ahk_world.tmp_path / "native" / "unavailable.txt"
    unavailable_flag.parent.mkdir(parents=True, exist_ok=True)
    unavailable_flag.touch()

    with _startup_gate(ahk_world.url, lambda: not unavailable_flag.exists()) as gate:
        script, _ = _build_native_harness(
            ahk_world.env,
            ahk_world.tmp_path,
            gate.server_port,
            """
SetTimer(Watchdog, -4000)
G_BufferedArgs := []
G_LaunchInBrowser := 0
G_OverrideSeqNum := ""
G_OverrideZID := ""
G_OverrideLanguage := ""
G_Launches := []
OnMessage(0x004A, Receive_WM_COPYDATA)
if (A_Args.Length > 0)
    G_BufferedArgs.Push(A_Args)
ForwardRequest("--desk`nbuffered ipc")
InitializeTrayMenu()
StartServerProcess()
stage := "wait_fail"
SetTimer(CheckAutoRecovery, 20)
CheckAutoRecovery() {
    global G_Startup, G_CurrentLang, G_ServerStatus, G_CurrentHIcon
    global G_Launches, G_Initialized, stage
    if stage == "wait_fail" && G_Startup.phase == "failed" {
        if G_CurrentLang != "" || G_ServerStatus == "Running"
            Fail("Transient failure projected fabricated language or Running status")
        if MenuLanguage() != "Current Language: Unavailable"
            Fail("Transient failure did not show Unavailable label: " MenuLanguage())
        expectedQ := CreateIconFromText("?", 0x808080, 0xFFFFFF)
        matchesQ := IconPixels(expectedQ) == IconPixels(G_CurrentHIcon)
        DllCall("DestroyIcon", "Ptr", expectedQ)
        if !matchesQ
            Fail("Transient failure tray icon pixels do not match '?'")
        if G_Launches.Length != 0
            Fail("Transient failure dispatched buffered IPC prematurely")
        FileDelete(A_ScriptDir "\\unavailable.txt")
        stage := "wait_recover"
        return
    }
    if stage == "wait_recover" && G_Startup.phase == "ready" && G_Initialized {
        if G_ServerStatus != "Running"
            Fail("Auto-recovery did not project Running status: " G_ServerStatus)
        FinishRequests(2)
    }
}
""",
            deadline=300,
            recovery_poll_ms=80,
            extra_functions=("Receive_WM_COPYDATA", "ExtractZidFromPath", "UrlEncodeComponent", "BuildDeskBrowserUrl"),
            extra_code=IPC_PORTS_AHK,
            replace_process_args=True,
        )
        _run_ahk(
            ahk_world.env.exe,
            script,
            args=(
                "--text-mode",
                "single",
                "--seq-num",
                "4",
                "--zid",
                "20261215091001",
                "--language",
                "de",
                "--desk",
                "initial text",
            ),
        )

    observed = (script.parent / "requests.txt").read_text(encoding="utf-8").splitlines()
    assert observed == [
        "desk|initial text|single|4|20261215091001|de",
        "desk|buffered ipc|multi|||",
    ]
    assert ahk_world.config_file.read_bytes() == before_ini


@pytest.mark.parametrize("failure", ["auth", "malformed", "config_error", "transient_then_auth", "disabled"])
def test_ahk_non_transient_startup_failures_do_not_auto_poll_or_recover(
    ahk_world: AhkWorld,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    """Non-transient failures (403, malformed, Config error, mid-recovery 403, disabled) halt polling until retry."""
    store = preference_store(ahk_world.server.config, ahk_world.server.resolved_paths)
    store.set("default_language", "de")
    case_dir = ahk_world.tmp_path / f"non_transient_{failure}"
    stage_file = case_dir / "native" / "stage.txt"
    stage_file.parent.mkdir(parents=True, exist_ok=True)
    initial_stage = "503" if failure == "transient_then_auth" else failure
    stage_file.write_text(initial_stage, encoding="utf-8")
    quiet_hits: list[str] = []

    secrets_target = ahk_world.tmp_path / f"secrets_{failure}.ini"
    if failure == "config_error":
        monkeypatch.setenv("KARDENWORT_SECRETS_FILE", str(secrets_target))
        monkeypatch.delenv("KARDENWORT_HOME", raising=False)

    def config_reply() -> tuple[int, bytes] | None:
        mode = stage_file.read_text(encoding="utf-8").strip() if stage_file.exists() else "retry"
        if mode == "503":
            return 503, b"{}"
        if mode == "auth":
            return 403, b"{}"
        if mode == "malformed":
            return 200, b'{"invalid":true}'
        if mode in ("quiet", "config_error", "disabled"):
            quiet_hits.append(mode)
            return None
        return None

    setup_code = (
        "LoadServerConfig()\n"
        if failure == "config_error"
        else ("G_ServerEnabled := false\n" if failure == "disabled" else "")
    )
    fix_secrets_code = (
        f'FileAppend("[server]`napi_key = {ahk_world.token}`n", "{secrets_target}", "UTF-8-RAW")\n'
        if failure == "config_error"
        else ""
    )
    check_status_code = (
        'if G_ServerStatus != "Config error"\n    Fail("Config error status lost: " G_ServerStatus)\n'
        if failure == "config_error"
        else (
            'if !InStr(G_ServerStatus, "disabled")\n    Fail("Disabled status lost: " G_ServerStatus)\n'
            if failure == "disabled"
            else ""
        )
    )
    if failure == "transient_then_auth":
        stage_body = """
stage := "wait_transient"
SetTimer(CheckStep, 20)
CheckStep() {
    global G_Startup, G_CurrentLang, G_ServerStatus, stage
    if stage == "wait_transient" && G_Startup.phase == "failed" {
        if G_Startup.recoveryPollMs != 60 || !IsObject(G_Startup.recoveryTimer)
            Fail("Transient failure did not arm recoveryTimer")
        SetStage("auth")
        stage := "wait_auth_halt"
        return
    }
    if stage == "wait_auth_halt" && !IsObject(G_Startup.recoveryTimer) && InStr(G_ServerStatus, "403") {
        if G_CurrentLang != "" || MenuLanguage() != "Current Language: Unavailable"
            Fail("Mid-recovery 403 did not remain Unavailable")
        SetStage("quiet")
        stage := "quiet_wait"
        SetTimer(CheckQuiet, -300)
        return
    }
    if stage == "retry" && G_Startup.phase == "ready" {
        AssertCommitted("de")
        ExitApp(0)
    }
}
"""
    else:
        stage_body = f"""
stage := "wait_fail"
SetTimer(CheckStep, 20)
CheckStep() {{
    global G_Startup, G_CurrentLang, G_ServerStatus, stage
    if stage == "wait_fail" && G_Startup.phase == "failed" {{
        if G_Startup.recoveryPollMs != 60
            Fail("recoveryPollMs was not wired into DeskStartup")
        if IsObject(G_Startup.recoveryTimer)
            Fail("Non-transient failure armed recoveryTimer unexpectedly")
        if G_CurrentLang != "" || MenuLanguage() != "Current Language: Unavailable"
            Fail("Non-transient failure did not show Unavailable")
        {check_status_code}
        {fix_secrets_code}
        SetStage("quiet")
        stage := "quiet_wait"
        SetTimer(CheckQuiet, -300)
        return
    }}
    if stage == "retry" && G_Startup.phase == "ready" {{
        AssertCommitted("de")
        ExitApp(0)
    }}
}}
"""

    with _startup_gate(ahk_world.url, lambda: True, config_reply=config_reply) as gate:
        script, _ = _build_native_harness(
            ahk_world.env,
            case_dir,
            gate.server_port,
            f"""
SetTimer(Watchdog, -5000)
InitializeTrayMenu()
{setup_code}StartServerProcess()
{stage_body}
CheckQuiet() {{
    global G_Startup, G_CurrentLang, G_ServerStatus, stage
    if G_Startup.phase != "failed" || G_CurrentLang != ""
        Fail("Non-transient failure unexpectedly auto-recovered")
    if IsObject(G_Startup.recoveryTimer)
        Fail("Non-transient failure still had active recoveryTimer")
    {check_status_code}
    SetStage("retry")
    stage := "retry"
    RetryStartupPreferences()
}}
""",
            deadline=250,
            recovery_poll_ms=60,
            token="" if failure == "config_error" else AHK_TOKEN,
            extra_code="""
SetStage(val) {
    tmp := A_ScriptDir "\\stage.tmp"
    try FileDelete(tmp)
    FileAppend(val, tmp, "UTF-8-RAW")
    FileMove(tmp, A_ScriptDir "\\stage.txt", 1)
}
""",
        )
        _run_ahk(ahk_world.env.exe, script)

    assert quiet_hits == []
    assert store.get("default_language") == "de"


def test_ahk_trigger_smart_action_recovers_on_demand_and_fails_closed_when_unavailable(
    ahk_world: AhkWorld,
) -> None:
    """TriggerSmartAction recovers committed language on demand when healthy and fails closed when unavailable."""
    store = preference_store(ahk_world.server.config, ahk_world.server.resolved_paths)
    store.set("default_language", "de")
    case_dir = ahk_world.tmp_path / "hotkey_on_demand"
    mode_file = case_dir / "native" / "mode.txt"
    mode_file.parent.mkdir(parents=True, exist_ok=True)
    mode_file.write_text("503", encoding="utf-8")
    blocked_hits: list[str] = []
    render_calls: list[str] = []

    def config_reply() -> tuple[int, bytes] | None:
        mode = mode_file.read_text(encoding="utf-8").strip() if mode_file.exists() else "ok"
        if mode == "503":
            return 503, b"{}"
        if mode == "403":
            return 403, b'{"status":"error","error_code":"TOKEN_INVALID"}'
        if mode == "malformed":
            return 200, b'{"invalid":true}'
        if mode == "blocked_check":
            blocked_hits.append(mode)
            return None
        return None

    def post_reply(path: str, _headers: Any, raw: bytes) -> tuple[int, bytes] | None:
        if path == "/api/v1/render":
            render_calls.append(raw.decode("utf-8"))
            return 200, b'{"html_b64":"b2s="}'
        return None

    stubs = """
SetMode(val) {
    tmp := A_ScriptDir "\\mode.tmp"
    try FileDelete(tmp)
    FileAppend(val, tmp, "UTF-8-RAW")
    FileMove(tmp, A_ScriptDir "\\mode.txt", 1)
}
SmartCopy(*) {
    global G_SmartCopyCalls
    G_SmartCopyCalls += 1
    A_Clipboard := "Haus"
    return true
}
LaunchKardenwortWindow(text, mode) {
    global G_NativeLaunches, G_CurrentLang
    G_NativeLaunches.Push(text "|" mode "|" G_CurrentLang)
    return true
}
LaunchBrowserTab(*) {
    global G_BrowserCalls
    G_BrowserCalls += 1
    return true
}
TrayTip(text := "", *) {
    global G_TrayTips
    G_TrayTips.Push(text)
}
"""
    with _startup_gate(ahk_world.url, lambda: True, config_reply=config_reply, post_reply=post_reply) as gate:
        script, _ = _build_native_harness(
            ahk_world.env,
            case_dir,
            gate.server_port,
            """
SetTimer(Watchdog, -5000)
G_PressCount := 0
G_CapturedText := ""
G_TapSingleMode := "single"
G_TapDoubleMode := "multi"
G_MultiTapTimeout := 40
G_LaunchInBrowser := 0
G_SplitGapLimit := 60
G_WindowCount := 0
G_SmartCopyCalls := 0
G_BrowserCalls := 0
G_NativeLaunches := []
G_TrayTips := []
InitializeTrayMenu()
StartServerProcess()
stage := "wait_fail"
SetTimer(CheckHotkeyRecovery, 20)
CheckHotkeyRecovery() {
    global G_Startup, G_CurrentLang, G_ServerStatus, G_ServerEnabled
    global G_SmartCopyCalls, G_PressCount, G_CapturedText, G_TrayTips
    global G_HandledArgs, G_Initialized, G_NativeLaunches, G_BrowserCalls, stage
    if stage == "wait_fail" && G_Startup.phase == "failed" {
        ; 1. Offline / 503 fails closed with zero SmartCopy
        if TriggerSmartAction() || G_CurrentLang != "" || G_SmartCopyCalls != 0 || G_PressCount != 0
            Fail("Offline TriggerSmartAction did not fail closed")
        lastTip := G_TrayTips.Length ? G_TrayTips[G_TrayTips.Length] : ""
        if lastTip != "Committed language is unavailable. Capture cancelled."
            Fail("Offline TriggerSmartAction missing cancel TrayTip")

        ; 2. 403 auth rejection fails closed with zero SmartCopy
        SetMode("403")
        if TriggerSmartAction() || G_CurrentLang != "" || G_SmartCopyCalls != 0 || G_PressCount != 0
            Fail("403 TriggerSmartAction did not fail closed")
        if !InStr(G_ServerStatus, "403")
            Fail("403 TriggerSmartAction did not surface HTTP 403 status: " G_ServerStatus)

        ; 3. Malformed snapshot fails closed with zero SmartCopy
        SetMode("malformed")
        if TriggerSmartAction() || G_CurrentLang != "" || G_SmartCopyCalls != 0 || G_PressCount != 0
            Fail("Malformed TriggerSmartAction did not fail closed")

        ; 4. Config error and disabled server fail closed without hitting controller
        SetMode("blocked_check")
        G_ServerStatus := "Config error"
        if TriggerSmartAction() || G_CurrentLang != "" || G_SmartCopyCalls != 0 || G_ServerStatus != "Config error"
            Fail("Config error TriggerSmartAction did not fail closed")
        G_ServerStatus := "Preferences unavailable (startup deadline)"
        G_ServerEnabled := false
        if TriggerSmartAction() || G_CurrentLang != "" || G_SmartCopyCalls != 0
            Fail("Disabled TriggerSmartAction did not fail closed")
        G_ServerEnabled := true

        ; 5. Healthy controller recovers committed language on first keypress
        SetMode("ok")
        if !TriggerSmartAction()
            Fail("Healthy TriggerSmartAction did not recover on first keypress")
        if G_CurrentLang != "de" || G_Startup.phase != "ready" || G_ServerStatus != "Running"
            Fail("Healthy TriggerSmartAction did not reconcile startup readiness")
        if G_SmartCopyCalls != 1 || G_CapturedText != "Haus"
            Fail("Healthy TriggerSmartAction did not execute SmartCopy")
        AssertCommitted("de")
        stage := "wait_drain"
        return
    }
    if stage == "wait_drain" && G_Initialized && G_HandledArgs.Length == 1 && G_NativeLaunches.Length == 1 {
        if G_NativeLaunches[1] != "Haus|single|de" || G_BrowserCalls != 0
            Fail("Unexpected hotkey launch: " G_NativeLaunches[1])
        ExitApp(0)
    }
}
""",
            deadline=250,
            recovery_poll_ms=0,
            extra_functions=("TriggerSmartAction", "HandleSmartAction", "FetchHtmlViaHttp"),
            extra_code=stubs,
        )
        _run_ahk(ahk_world.env.exe, script)

    assert blocked_hits == []
    assert render_calls == []
    assert store.get("default_language") == "de"


def test_ahk_set_language_promotes_failed_startup_to_ready_and_drains_buffered_work(
    ahk_world: AhkWorld,
) -> None:
    """Successful SetLanguage after startup failure promotes G_Startup to ready, Running, and drains buffered work."""
    store = preference_store(ahk_world.server.config, ahk_world.server.resolved_paths)
    store.set("default_language", "de")
    before_ini = ahk_world.config_file.read_bytes()
    case_dir = ahk_world.tmp_path / "set_language_promote"
    unavailable_flag = case_dir / "native" / "unavailable.txt"
    unavailable_flag.parent.mkdir(parents=True, exist_ok=True)
    unavailable_flag.touch()

    def forward_post(path: str, headers: Any, raw: bytes) -> tuple[int, bytes] | None:
        if path != "/api/v1/set-language":
            return None
        req = Request(
            ahk_world.url + path,
            data=raw,
            headers={
                "X-API-Token": headers.get("X-API-Token", ""),
                "Content-Type": headers.get("Content-Type", "application/json; charset=utf-8"),
            },
            method="POST",
        )
        try:
            resp = urlopen(req, timeout=5)
        except Exception as exc:
            if not hasattr(exc, "code"):
                raise
            resp = exc
        with resp:
            return resp.status, resp.read()

    with _startup_gate(ahk_world.url, lambda: not unavailable_flag.exists(), post_reply=forward_post) as gate:
        script, _ = _build_native_harness(
            ahk_world.env,
            case_dir,
            gate.server_port,
            """
SetTimer(Watchdog, -5000)
G_BufferedArgs := [["queued-before-set-lang"]]
InitializeTrayMenu()
StartServerProcess()
stage := "wait_fail"
SetTimer(CheckSetLanguagePromote, 20)
CheckSetLanguagePromote() {
    global G_Startup, G_CurrentLang, G_ServerStatus, G_Initialized, G_HandledArgs, stage
    if stage == "wait_fail" && G_Startup.phase == "failed" {
        if G_CurrentLang != "" || G_ServerStatus == "Running" || G_Initialized || G_HandledArgs.Length != 0
            Fail("Failed startup state invalid before SetLanguage")
        if MenuLanguage() != "Current Language: Unavailable"
            Fail("Failed startup did not show Unavailable before SetLanguage")
        FileDelete(A_ScriptDir "\\unavailable.txt")
        if !SetLanguage("fr")
            Fail("SetLanguage(fr) failed against healthy controller")
        if G_CurrentLang != "fr"
            Fail("SetLanguage(fr) did not update G_CurrentLang")
        if G_Startup.phase != "ready"
            Fail("SetLanguage(fr) left G_Startup.phase=" G_Startup.phase)
        if IsObject(G_Startup.recoveryTimer)
            Fail("SetLanguage(fr) left recoveryTimer armed")
        if G_ServerStatus != "Running"
            Fail("SetLanguage(fr) did not set G_ServerStatus=Running: " G_ServerStatus)
        AssertCommitted("fr")
        stage := "wait_drain"
        return
    }
    if stage == "wait_drain" && G_Initialized && G_HandledArgs.Length == 1 {
        ExitApp(0)
    }
}
""",
            deadline=250,
            recovery_poll_ms=5000,
        )
        _run_ahk(ahk_world.env.exe, script)

    assert store.get("default_language") == "fr"
    assert ahk_world.config_file.read_bytes() == before_ini


@pytest.mark.parametrize("mode", ["config_error", "disabled"])
def test_ahk_set_language_fails_closed_under_config_error_and_disabled_server(
    ahk_world: AhkWorld,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """SetLanguage fails closed under Config error and disabled server with zero HTTP calls or PromoteReady."""
    store = preference_store(ahk_world.server.config, ahk_world.server.resolved_paths)
    store.set("default_language", "de")
    before_ini = ahk_world.config_file.read_bytes()
    case_dir = ahk_world.tmp_path / f"set_lang_fail_closed_{mode}"
    stage_file = case_dir / "native" / "stage.txt"
    stage_file.parent.mkdir(parents=True, exist_ok=True)
    stage_file.write_text("blocked", encoding="utf-8")
    blocked_requests: list[str] = []

    secrets_target = ahk_world.tmp_path / f"set_lang_secrets_{mode}.ini"
    if mode == "config_error":
        monkeypatch.setenv("KARDENWORT_SECRETS_FILE", str(secrets_target))
        monkeypatch.delenv("KARDENWORT_HOME", raising=False)

    def current_stage() -> str:
        return stage_file.read_text(encoding="utf-8").strip() if stage_file.exists() else "retry"

    def config_reply() -> tuple[int, bytes] | None:
        if current_stage() == "blocked":
            blocked_requests.append("GET /api/v1/config")
        return None

    def forward_post(path: str, headers: Any, raw: bytes) -> tuple[int, bytes] | None:
        if current_stage() == "blocked":
            blocked_requests.append(f"POST {path}")
        req = Request(
            ahk_world.url + path,
            data=raw,
            headers={
                "X-API-Token": headers.get("X-API-Token", ""),
                "Content-Type": headers.get("Content-Type", "application/json; charset=utf-8"),
            },
            method="POST",
        )
        try:
            resp = urlopen(req, timeout=5)
        except Exception as exc:
            if not hasattr(exc, "code"):
                raise
            resp = exc
        with resp:
            return resp.status, resp.read()

    stubs = """
SetStage(val) {
    tmp := A_ScriptDir "\\stage.tmp"
    try FileDelete(tmp)
    FileAppend(val, tmp, "UTF-8-RAW")
    FileMove(tmp, A_ScriptDir "\\stage.txt", 1)
}
SmartCopy(*) {
    global G_SmartCopyCalls
    G_SmartCopyCalls += 1
    A_Clipboard := "Haus"
    return true
}
LaunchKardenwortWindow(text, mode) {
    global G_NativeLaunches, G_CurrentLang
    G_NativeLaunches.Push(text "|" mode "|" G_CurrentLang)
    return true
}
LaunchBrowserTab(*) {
    global G_BrowserCalls
    G_BrowserCalls += 1
    return true
}
TrayTip(text := "", *) {
    global G_TrayTips
    G_TrayTips.Push(text)
}
"""
    if mode == "config_error":
        body = f"""
SetTimer(Watchdog, -5000)
G_PressCount := 0
G_CapturedText := ""
G_TapSingleMode := "single"
G_TapDoubleMode := "multi"
G_MultiTapTimeout := 40
G_LaunchInBrowser := 0
G_SmartCopyCalls := 0
G_BrowserCalls := 0
G_NativeLaunches := []
G_TrayTips := []
G_BufferedArgs := [["queued-under-config-error"]]
InitializeTrayMenu()
LoadServerConfig()
if (G_ServerStatus != "Config error")
    Fail("LoadServerConfig did not enter Config error: " G_ServerStatus)
StartServerProcess()
if (!IsObject(G_Startup) || G_Startup.phase != "failed" || G_ServerStatus != "Config error")
    Fail("StartServerProcess did not stay failed/Config error")
if (SetLanguage("en"))
    Fail("SetLanguage(en) succeeded under Config error")
if (G_ServerStatus != "Config error")
    Fail("SetLanguage(en) clobbered Config error status to: " G_ServerStatus)
if (!IsSet(G_ServerConfigError) || !G_ServerConfigError)
    Fail("G_ServerConfigError was not preserved as true under Config error")
if (G_CurrentLang != "" || G_Startup.phase != "failed" || G_HandledArgs.Length != 0)
    Fail("SetLanguage(en) mutated state under Config error")
if (SetLanguage("en", false))
    Fail("SetLanguage(en, false) succeeded under Config error")
if (G_ServerStatus != "Config error" || G_CurrentLang != "" || G_Startup.phase != "failed")
    Fail("SetLanguage(en, false) mutated state under Config error")
if (EnsureCommittedLanguageReady())
    Fail("EnsureCommittedLanguageReady bypassed Config error after SetLanguage")
if (TriggerSmartAction() || G_SmartCopyCalls != 0 || G_CurrentLang != "" || G_Startup.phase != "failed")
    Fail("TriggerSmartAction bypassed Config error after SetLanguage")
if (G_ServerStatus != "Config error" || G_HandledArgs.Length != 0)
    Fail("Post-TriggerSmartAction state mutated under Config error")

FileAppend("[server]`napi_key = {ahk_world.token}`n", "{secrets_target}", "UTF-8-RAW")
SetStage("retry")
RetryStartupPreferences()
SetTimer(CheckRecovered, 20)
CheckRecovered() {{
    global G_Startup, G_ServerStatus, G_ServerConfigError, G_Initialized, G_HandledArgs
    if (IsObject(G_Startup) && G_Startup.phase == "ready" && G_Initialized && G_HandledArgs.Length == 1) {{
        if (G_ServerStatus != "Running")
            Fail("Retry did not project Running: " G_ServerStatus)
        if (IsSet(G_ServerConfigError) && G_ServerConfigError)
            Fail("Retry did not clear G_ServerConfigError")
        AssertCommitted("de")
        ExitApp(0)
    }}
}}
"""
    else:
        body = """
SetTimer(Watchdog, -5000)
G_PressCount := 0
G_CapturedText := ""
G_TapSingleMode := "single"
G_TapDoubleMode := "multi"
G_MultiTapTimeout := 40
G_LaunchInBrowser := 0
G_SmartCopyCalls := 0
G_BrowserCalls := 0
G_NativeLaunches := []
G_TrayTips := []
G_BufferedArgs := [["queued-under-disabled"]]
G_ServerEnabled := false
InitializeTrayMenu()
StartServerProcess()
if (!IsObject(G_Startup) || G_Startup.phase != "failed")
    Fail("StartServerProcess did not mark disabled startup failed")
initialStatus := G_ServerStatus
if (IsObject(G_Startup.recoveryTimer))
    Fail("Disabled startup armed recoveryTimer")
if (SetLanguage("fr"))
    Fail("SetLanguage(fr) succeeded under disabled server")
if (G_Startup.phase != "failed" || G_ServerStatus != initialStatus || G_ServerStatus == "Running")
    Fail("SetLanguage(fr) mutated phase/status under disabled server: " G_Startup.phase "|" G_ServerStatus)
if (G_CurrentLang != "" || G_HandledArgs.Length != 0)
    Fail("SetLanguage(fr) mutated language or drained work under disabled server")
if (SetLanguage("fr", false))
    Fail("SetLanguage(fr, false) succeeded under disabled server")
if (G_Startup.phase != "failed" || G_ServerStatus != initialStatus || G_CurrentLang != "")
    Fail("SetLanguage(fr, false) mutated state under disabled server")
if (EnsureCommittedLanguageReady() || TriggerSmartAction() || G_SmartCopyCalls != 0)
    Fail("Hotkey/EnsureCommittedLanguageReady did not fail closed under disabled server")
SetTimer(FinishDisabled, -150)
FinishDisabled() {
    global G_Startup, G_CurrentLang, G_ServerStatus, G_Initialized, G_HandledArgs, initialStatus
    if (G_Startup.phase != "failed" || G_CurrentLang != "" || G_ServerStatus != initialStatus)
        Fail("Disabled server mutated asynchronously: " G_Startup.phase "|" G_ServerStatus)
    if (G_Initialized || G_HandledArgs.Length != 0)
        Fail("Disabled server drained buffered work asynchronously")
    ExitApp(0)
}
"""

    with _startup_gate(ahk_world.url, lambda: True, config_reply=config_reply, post_reply=forward_post) as gate:
        script, marker = _build_native_harness(
            ahk_world.env,
            case_dir,
            gate.server_port,
            body,
            deadline=250,
            recovery_poll_ms=60,
            token="" if mode == "config_error" else AHK_TOKEN,
            extra_functions=("TriggerSmartAction", "HandleSmartAction"),
            extra_code=stubs,
        )
        _run_ahk(ahk_world.env.exe, script)

    assert blocked_requests == []
    assert not marker.exists()
    assert store.get("default_language") == "de"
    assert ahk_world.config_file.read_bytes() == before_ini


_D13_ACTION_SPECS: dict[str, dict[str, str]] = {
    "save": {
        "func": "ActionSaveStartIO",
        "path": "/session/save",
        "ok_event": "EV_SAVE_SUCCESS",
        "fail_event": "EV_SAVE_FAILED",
        "cli_subcmd": "edit-save",
        "valid_body": '{"status":"success","session_zid":"20261228153324","fingerprint":"fp-d13"}',
    },
    "export": {
        "func": "ActionExportStartIO",
        "path": "/session/export",
        "ok_event": "EV_EXPORT_DONE",
        "fail_event": "EV_EXPORT_FAILED",
        "cli_subcmd": "export --selection-manifest",
        "valid_body": (
            '{"status":"success","session_zid":"20261228153324",'
            '"delivery_state":"favorites_saved","exported_count":1,"import_started":false}'
        ),
    },
    "retext": {
        "func": "ActionRetextStartIO",
        "path": "/session/retext",
        "ok_event": "EV_RETEXT_DONE",
        "fail_event": "EV_RETEXT_FAILED",
        "cli_subcmd": "retext --selection-manifest",
        "valid_body": '{"status":"success","session_zid":"20261228153324","sentences":{"1":"S1"}}',
    },
    "reword": {
        "func": "ActionReprocessStartIO",
        "path": "/session/reword",
        "ok_event": "EV_REPROCESS_DONE",
        "fail_event": "EV_REPROCESS_FAILED",
        "cli_subcmd": "reprocess --selection-manifest",
        "valid_body": '{"status":"success","session_zid":"20261228153324","updated_rows":1}',
    },
}


def _d13_unused_loopback_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _d13_run_native_action_probe(
    ahk_env: AhkEnv,
    case_dir: Path,
    *,
    action: str,
    port: int,
    token: str = AHK_TOKEN,
    cli_exit_code: int = 0,
) -> dict[str, Any]:
    spec = _D13_ACTION_SPECS[action]
    case_dir.mkdir(parents=True, exist_ok=True)
    temp_dir = case_dir / "temp"
    temp_dir.mkdir(parents=True, exist_ok=True)

    json_lib = ahk_env.native_script.parents[1] / "Lib" / "JsonParser.ahk"
    b64_lib = ahk_env.native_script.parents[1] / "Lib" / "B64Util.ahk"
    jp_text = re.sub(r"^#Requires[^\r\n]*\r?\n?", "", json_lib.read_text(encoding="utf-8-sig"))
    needed = (
        "FormatHttpHost",
        "BuildEndpointBaseUrl",
        "SanitizeDiagnostic",
        "ResolveControllerEndpoint",
        "_ExtractHttpErrorCode",
        "JSON_Stringify",
        "SendControllerRequest",
        spec["func"],
    )
    extracted = "\n".join(_extract_ahk_function(ahk_env.source, fn) for fn in needed if f"\n{fn}(" in ahk_env.source)
    out_file = case_dir / "result.json"

    harness = f"""#Requires AutoHotkey v2.0
#NoTrayIcon
#SingleInstance Off
#Include "{b64_lib}"
global G_ServerHost := "127.0.0.1"
global G_ServerPort := {port}
global G_ControllerPort := {port}
global G_ServerApiKey := "{token}"
global G_FsmTestMode := false
global EV_SAVE_SUCCESS := "EV_SAVE_SUCCESS"
global EV_SAVE_FAILED := "EV_SAVE_FAILED"
global EV_EXPORT_DONE := "EV_EXPORT_DONE"
global EV_EXPORT_FAILED := "EV_EXPORT_FAILED"
global EV_RETEXT_DONE := "EV_RETEXT_DONE"
global EV_RETEXT_FAILED := "EV_RETEXT_FAILED"
global EV_REPROCESS_DONE := "EV_REPROCESS_DONE"
global EV_REPROCESS_FAILED := "EV_REPROCESS_FAILED"
global EV_SAVE_CLICK := "EV_SAVE_CLICK"
global G_DeskPythonPath := "fake-python"
global G_DeskScriptPath := "fake-desk.py"
global G_LastControllerError := ""
global G_CliCount := 0
global G_LastCliCmd := ""
global G_Events := []
global G_LastPayloadStatus := ""
global G_LastPayloadAsync := -1
global G_LastPayloadResp := ""
global G_MsgBoxCount := 0

class FakeBrowser {{
    captureSaveSnapshot() {{
        return '[{{"row_id":0,"sentence_idx":1,"token_order":0,"column":"WordSource","value":"Heim"}}]'
    }}
    startPolling() {{
    }}
}}
UpdateStatus(*) {{
}}
WatchFile(*) {{
}}
WorkerWatchdogTimeout(*) {{
}}
KardenMsgBox(*) {{
    global G_MsgBoxCount
    G_MsgBoxCount += 1
}}
FsmDispatch(g, ev, payload := 0) {{
    global G_Events, G_LastPayloadStatus, G_LastPayloadAsync, G_LastPayloadResp
    G_Events.Push(ev)
    if (payload is Map) {{
        if payload.Has("status")
            G_LastPayloadStatus := String(payload["status"])
    }} else if IsObject(payload) {{
        if payload.HasProp("status")
            G_LastPayloadStatus := String(payload.status)
        if payload.HasProp("isAsync")
            G_LastPayloadAsync := payload.isAsync ? 1 : 0
        if payload.HasProp("response")
            G_LastPayloadResp := String(payload.response)
    }}
}}
RunSilent(cmd, &out, &err) {{
    global G_CliCount, G_LastCliCmd
    G_CliCount += 1
    G_LastCliCmd := cmd
    out := '{{"status":"success","session_zid":"20261228153324","fingerprint":"fp-cli",'
        . '"message":"offline-cli-ok","delivery_state":"favorites_saved","exported_count":1}}'
    err := "CLI boundary counted only"
    return {cli_exit_code}
}}

g := {{
    TextMode: "multi",
    CurrentStatusText: "",
    TimerWorkerWatchdog: "",
    FsmMemory: Map(
        "ExportSelection", "[0]",
        "PendingRetext", false,
        "RetextSelection", "[0]",
        "PendingReprocess", false,
        "ReprocessSelection", "[0]"
    ),
    wb: {{document: {{parentWindow: FakeBrowser()}}}},
    ZID: "20261228153324",
    Lang: "de",
    TsvPath: A_Temp "\\unused.tsv"
}}
{spec["func"]}(g, 0)
evJoined := ""
for idx, ev in G_Events {{
    evJoined .= (idx > 1 ? "," : "") ev
}}
res := '{{"cli":' G_CliCount
    . ',"events":' JSON_Stringify(evJoined)
    . ',"payload_status":' JSON_Stringify(G_LastPayloadStatus)
    . ',"payload_async":' G_LastPayloadAsync
    . ',"payload_response":' JSON_Stringify(G_LastPayloadResp)
    . ',"last_cli_cmd":' JSON_Stringify(G_LastCliCmd)
    . ',"diag":' JSON_Stringify(G_LastControllerError)
    . ',"msgbox":' G_MsgBoxCount '}}'
try FileDelete("{out_file}")
FileAppend(res, "{out_file}", "UTF-8-RAW")
ExitApp(0)
""" + "\n" + jp_text + "\n" + extracted

    script = case_dir / "d13_probe.ahk"
    script.write_text(harness, encoding="utf-8")
    env = dict(os.environ)
    env["TEMP"] = str(temp_dir)
    env["TMP"] = str(temp_dir)
    proc = subprocess.run(
        [str(ahk_env.exe), "/ErrorStdOut", str(script)],
        cwd=str(temp_dir),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    parsed = json.loads(out_file.read_text(encoding="utf-8"))
    leftover = sorted(p.name for p in temp_dir.glob("karden_*"))
    parsed["leftover_tmp"] = leftover
    return parsed


def _d13_run_persist_selection_probe(
    ahk_env: AhkEnv,
    case_dir: Path,
    *,
    port: int,
    token: str = AHK_TOKEN,
) -> str:
    case_dir.mkdir(parents=True, exist_ok=True)
    temp_dir = case_dir / "temp"
    temp_dir.mkdir(parents=True, exist_ok=True)

    json_lib = ahk_env.native_script.parents[1] / "Lib" / "JsonParser.ahk"
    jp_text = re.sub(r"^#Requires[^\r\n]*\r?\n?", "", json_lib.read_text(encoding="utf-8-sig"))
    needed = (
        "FormatHttpHost",
        "BuildEndpointBaseUrl",
        "SanitizeDiagnostic",
        "ResolveControllerEndpoint",
        "_ExtractHttpErrorCode",
        "JSON_Stringify",
        "SendControllerRequest",
        "OnAhkCall",
    )
    extracted = "\n".join(_extract_ahk_function(ahk_env.source, fn) for fn in needed if f"\n{fn}(" in ahk_env.source)
    out_file = case_dir / "persist_out.txt"

    harness = f"""#Requires AutoHotkey v2.0
#NoTrayIcon
#SingleInstance Off
global G_ServerHost := "127.0.0.1"
global G_ServerPort := {port}
global G_ControllerPort := {port}
global G_ServerApiKey := "{token}"
global G_LastControllerError := ""
global EV_DIRTY := "DIRTY", EV_CLEAN := "CLEAN"
GuiClose(*) {{
}}
KardenMsgBox(*) {{
}}
FsmDispatch(*) {{
}}
UpdateButtonState(*) {{
}}
UpdateStatus(*) {{
}}
g := {{ZID: "20261228153324", Lang: "de", TsvPath: A_Temp "\\unused.tsv", FsmMemory: Map()}}
payload := '{{"session_zid":"20261228153324","language":"de","deltas":['
    . '{{"row_id":0,"sentence_idx":1,"token_order":0,"column":"DeskSelected","value":"1"}}]}}'
ret := OnAhkCall(g, "persist_selection", payload)
try FileDelete("{out_file}")
FileAppend(String(ret), "{out_file}", "UTF-8-RAW")
ExitApp(0)
""" + "\n" + jp_text + "\n" + extracted

    script = case_dir / "d13_persist_probe.ahk"
    script.write_text(harness, encoding="utf-8")
    env = dict(os.environ)
    env["TEMP"] = str(temp_dir)
    env["TMP"] = str(temp_dir)
    proc = subprocess.run(
        [str(ahk_env.exe), "/ErrorStdOut", str(script)],
        cwd=str(temp_dir),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return out_file.read_text(encoding="utf-8")


@pytest.mark.parametrize("action", ["save", "export", "retext", "reword"])
def test_ahk_save_admission_d13_valid_200_and_proven_offline_controls(
    ahk_env: AhkEnv,
    tmp_path: Path,
    action: str,
) -> None:
    """D13 native control: valid HTTP 200 uses 0 CLI calls (distinguishing async export); proven offline falls back."""
    spec = _D13_ACTION_SPECS[action]
    received: list[tuple[str, dict[str, Any]]] = []
    reply_state: dict[str, bytes] = {"body": spec["valid_body"].encode("utf-8")}

    class _ValidHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            received.append((self.path, json.loads(raw.decode("utf-8"))))
            body = reply_state["body"]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: Any) -> None:
            return

    server = create_browser_test_server(_ValidHandler)
    server.start()
    try:
        # 1. Valid HTTP 200 -> 0 CLI invocations, exact success event, clean temp dir
        res_ok = _d13_run_native_action_probe(
            ahk_env, tmp_path / f"{action}_200_valid", action=action, port=server.server_port
        )
        assert len(received) == 1 and received[0][0] == spec["path"], (action, received)
        assert res_ok["cli"] == 0, (action, res_ok)
        assert res_ok["events"] == spec["ok_event"], (action, res_ok)
        assert res_ok["leftover_tmp"] == [], (action, res_ok)

        # For Export, verify async import_started=true is distinguishable from completed favorites_saved
        if action == "export":
            assert res_ok["payload_async"] == 0, res_ok
            reply_state["body"] = json.dumps(
                {
                    "status": "success",
                    "session_zid": "20261228153324",
                    "delivery_state": "import_started",
                    "exported_count": 1,
                    "import_started": True,
                    "pid": 4321,
                    "log": "fake.log",
                }
            ).encode("utf-8")
            res_async = _d13_run_native_action_probe(
                ahk_env, tmp_path / "export_200_async", action="export", port=server.server_port
            )
            assert res_async["cli"] == 0 and res_async["events"] == spec["ok_event"], res_async
            assert res_async["payload_async"] == 1 and res_async["payload_status"] == "started", res_async
            assert res_async["leftover_tmp"] == [], res_async

            for sync_state in ("import_complete", "ready"):
                reply_state["body"] = json.dumps(
                    {
                        "status": "success",
                        "session_zid": "20261228153324",
                        "delivery_state": sync_state,
                        "exported_count": 1,
                        "import_started": False,
                    }
                ).encode("utf-8")
                res_sync = _d13_run_native_action_probe(
                    ahk_env, tmp_path / f"export_200_{sync_state}", action="export", port=server.server_port
                )
                assert res_sync["cli"] == 0 and res_sync["events"] == spec["ok_event"], (sync_state, res_sync)
                assert res_sync["payload_async"] == 0 and res_sync["payload_status"] == "success", (
                    sync_state,
                    res_sync,
                )
                assert res_sync["leftover_tmp"] == [], (sync_state, res_sync)
    finally:
        server.server_close()

    # 2. Proven offline (unbound loopback port, 0 HTTP receipts) -> at most 1 CLI fallback with expected subcommand
    closed_port = _d13_unused_loopback_port()
    res_off = _d13_run_native_action_probe(
        ahk_env, tmp_path / f"{action}_offline", action=action, port=closed_port, cli_exit_code=0
    )
    assert res_off["cli"] == 1, (action, res_off)
    assert res_off["events"] == spec["ok_event"], (action, res_off)
    if action == "save":
        ack_obj = json.loads(res_off["payload_response"])
        assert ack_obj["status"] == "success" and ack_obj["session_zid"] == "20261228153324", ack_obj
    assert spec["cli_subcmd"] in res_off["last_cli_cmd"], (action, res_off)
    assert res_off["leftover_tmp"] == [], (action, res_off)


@pytest.mark.parametrize("action", ["save", "export", "retext", "reword"])
def test_ahk_save_admission_d13_refusals_and_uncertainty_forbid_cli_fallback(
    ahk_env: AhkEnv,
    tmp_path: Path,
    action: str,
) -> None:
    """D13 native RED: 400/403/404/409, confirmed-commit timeout, & unusable 200 MUST produce 0 CLI fallbacks."""
    spec = _D13_ACTION_SPECS[action]
    mode_state: dict[str, Any] = {"mode": "400", "release": threading.Event(), "received": [], "committed": 0}

    class _FaultHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            mode_state["received"].append((self.path, json.loads(raw.decode("utf-8"))))
            mode = mode_state["mode"]
            if mode == "timeout_committed":
                mode_state["committed"] += 1
                mode_state["release"].wait(7.0)
                return
            if mode == "200_empty":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if mode == "200_empty_obj":
                body = b"{}"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if mode == "200_non_json":
                body = b"<html>gateway-corrupt</html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if mode == "200_wrong_session_zid":
                body = b'{"status":"success","session_zid":"foreign-session"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if mode == "200_missing_session_zid":
                body = b'{"status":"success"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            code = int(mode)
            err_map = {400: "INVALID_PAYLOAD", 403: "UNAUTHORIZED", 404: "NOT_FOUND", 409: "ROW_STALE"}
            body = json.dumps({"status": "error", "error_code": err_map[code], "message": f"refused {code}"}).encode(
                "utf-8"
            )
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: Any) -> None:
            return

    server = create_browser_test_server(_FaultHandler)
    server.start()
    observations: dict[str, dict[str, Any]] = {}
    try:
        modes = [
            "400",
            "403",
            "404",
            "409",
            "timeout_committed",
            "200_empty",
            "200_empty_obj",
            "200_non_json",
            "200_wrong_session_zid",
        ]
        if action == "save":
            modes.append("200_missing_session_zid")
        for mode in modes:
            mode_state["mode"] = mode
            mode_state["received"].clear()
            mode_state["committed"] = 0
            mode_state["release"].clear()
            try:
                obs = _d13_run_native_action_probe(
                    ahk_env, tmp_path / f"{action}_{mode}", action=action, port=server.server_port, cli_exit_code=1
                )
            finally:
                mode_state["release"].set()
            obs["http_received"] = len(mode_state["received"])
            obs["server_committed"] = mode_state["committed"]
            observations[mode] = obs
    finally:
        mode_state["release"].set()
        server.server_close()

    violations: list[str] = []
    for mode, obs in observations.items():
        if obs["http_received"] != 1:
            violations.append(f"{mode}: expected 1 HTTP receipt, got {obs['http_received']}")
        if obs["cli"] != 0:
            violations.append(f"{mode}: forbidden CLI fallback count={obs['cli']} cmd={obs['last_cli_cmd']!r}")
        if obs["events"] == spec["ok_event"]:
            violations.append(f"{mode}: speculative success event {obs['events']!r} (status={obs['payload_status']!r})")
        if obs["leftover_tmp"]:
            violations.append(f"{mode}: leftover temp files {obs['leftover_tmp']}")
    assert not violations, f"D13 violations for {action}: {violations} | observations={observations}"


def test_ahk_save_admission_d13_persist_selection_classifies_refusal_timeout_and_malformed_200(
    ahk_env: AhkEnv,
    tmp_path: Path,
) -> None:
    """D13 persist_selection RED: distinguishes definite refusal vs post-dispatch timeout vs unusable 200 vs offline."""
    mode_state: dict[str, Any] = {"mode": "200_valid", "release": threading.Event(), "received": 0}

    class _PersistHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            mode_state["received"] += 1
            mode = mode_state["mode"]
            if mode == "timeout_committed":
                mode_state["release"].wait(7.0)
                return
            if mode == "200_valid":
                body = b'{"status":"success","session_zid":"20261228153324","fingerprint":"fp-sel"}'
                self.send_response(200)
            elif mode == "200_empty":
                body = b""
                self.send_response(200)
            elif mode == "200_empty_obj":
                body = b"{}"
                self.send_response(200)
            elif mode == "200_non_json":
                body = b"not-json"
                self.send_response(200)
            else:
                code = int(mode)
                body = json.dumps({"status": "error", "error_code": "ROW_STALE", "message": "stale"}).encode("utf-8")
                self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def log_message(self, *_args: Any) -> None:
            return

    server = create_browser_test_server(_PersistHandler)
    server.start()
    raw_results: dict[str, str] = {}
    try:
        modes = (
            "200_valid", "400", "403", "404", "409",
            "timeout_committed", "200_empty", "200_empty_obj", "200_non_json",
        )
        for mode in modes:
            mode_state["mode"] = mode
            mode_state["release"].clear()
            try:
                raw_results[mode] = _d13_run_persist_selection_probe(
                    ahk_env, tmp_path / f"persist_{mode}", port=server.server_port
                )
            finally:
                mode_state["release"].set()
    finally:
        mode_state["release"].set()
        server.server_close()

    raw_results["offline"] = _d13_run_persist_selection_probe(
        ahk_env, tmp_path / "persist_offline", port=_d13_unused_loopback_port()
    )

    # 1. Valid 200 control succeeds
    valid_parsed = json.loads(raw_results["200_valid"])
    assert valid_parsed.get("status") == "success", valid_parsed

    # 2. Refusals (400/403/404/409) vs post-dispatch timeout vs unusable 200 vs offline MUST classify distinctly
    violations: list[str] = []
    for code in ("400", "403", "404", "409"):
        try:
            obj = json.loads(raw_results[code])
        except Exception as exc:
            violations.append(f"{code}: non-JSON {raw_results[code]!r} ({exc})")
            continue
        if obj.get("ok") is not False:
            violations.append(f"{code}: expected ok=false, got {obj}")
        if obj.get("outcome") != "refused" and obj.get("uncertain") is not False:
            violations.append(f"{code}: missing explicit refusal classification in {obj}")

    for unc_mode in ("timeout_committed", "200_empty", "200_empty_obj", "200_non_json"):
        try:
            obj = json.loads(raw_results[unc_mode])
        except Exception as exc:
            violations.append(f"{unc_mode}: non-JSON {raw_results[unc_mode]!r} ({exc})")
            continue
        if obj.get("ok") is not False:
            violations.append(f"{unc_mode}: expected ok=false, got {obj}")
        if obj.get("uncertain") is not True and obj.get("outcome") != "uncertain":
            violations.append(f"{unc_mode}: missing explicit uncertain classification in {obj}")

    off_obj = json.loads(raw_results["offline"])
    if off_obj.get("ok") is not False or (
        off_obj.get("outcome") != "offline" and off_obj.get("uncertain") is not False
    ):
        violations.append(f"offline: expected non-uncertain offline classification, got {off_obj}")

    assert not violations, f"D13 persist_selection violations: {violations} | raw={raw_results}"


_D13_FAILED_IO_SPECS: dict[str, dict[str, str]] = {
    "save": {
        "state": "FSM_SAVING",
        "start_ev": "EV_SAVE_CLICK",
        "fail_ev": "EV_SAVE_FAILED",
        "start_apply": "ActionSaveStartApply",
        "start_io": "ActionSaveStartIO",
        "fail_apply": "ActionSaveFailedApply",
        "fail_io": "ActionSaveFailedIO",
        "refused_status": "Save refused; changes retained",
        "def_fail_status": "Save failed",
        "bad_modal_prefix": "Save failed:",
    },
    "export": {
        "state": "FSM_EXPORTING",
        "start_ev": "EV_EXPORT_CLICK",
        "fail_ev": "EV_EXPORT_FAILED",
        "start_apply": "ActionExportStartApply",
        "start_io": "ActionExportStartIO",
        "fail_apply": "ActionExportFailedApply",
        "fail_io": "ActionExportFailedIO",
        "refused_status": "Export refused; selection retained",
        "def_fail_status": "Export failed",
        "bad_modal_prefix": "Export failed:",
    },
    "retext": {
        "state": "FSM_RETEXTING",
        "start_ev": "EV_RETEXT_CLICK",
        "fail_ev": "EV_RETEXT_FAILED",
        "start_apply": "ActionRetextStartApply",
        "start_io": "ActionRetextStartIO",
        "fail_apply": "ActionRetextFailedApply",
        "fail_io": "ActionRetextFailedIO",
        "refused_status": "Re-text refused",
        "def_fail_status": "Re-text failed",
        "bad_modal_prefix": "Failed to start re-texting:",
    },
    "reword": {
        "state": "FSM_REPROCESSING",
        "start_ev": "EV_REPROCESS_CLICK",
        "fail_ev": "EV_REPROCESS_FAILED",
        "start_apply": "ActionReprocessStartApply",
        "start_io": "ActionReprocessStartIO",
        "fail_apply": "ActionReprocessFailedApply",
        "fail_io": "ActionReprocessFailedIO",
        "refused_status": "Re-process refused; selection retained",
        "def_fail_status": "Re-process failed",
        "bad_modal_prefix": "Failed to start re-processing:",
    },
}


def _d13_run_real_fsm_failed_io_probe(
    ahk_env: AhkEnv,
    case_dir: Path,
    *,
    action: str,
    port: int,
    token: str = AHK_TOKEN,
    cli_exit_code: int = 1,
) -> dict[str, Any]:
    spec = _D13_FAILED_IO_SPECS[action]
    case_dir.mkdir(parents=True, exist_ok=True)
    temp_dir = case_dir / "temp"
    temp_dir.mkdir(parents=True, exist_ok=True)

    json_lib = ahk_env.native_script.parents[1] / "Lib" / "JsonParser.ahk"
    b64_lib = ahk_env.native_script.parents[1] / "Lib" / "B64Util.ahk"
    jp_text = re.sub(r"^#Requires[^\r\n]*\r?\n?", "", json_lib.read_text(encoding="utf-8-sig"))
    needed = (
        "FormatHttpHost",
        "BuildEndpointBaseUrl",
        "SanitizeDiagnostic",
        "ResolveControllerEndpoint",
        "_ExtractHttpErrorCode",
        "JSON_Stringify",
        "SendControllerRequest",
        "FsmInit",
        "FsmDispatch",
        "FsmLog",
        "UpdateStatus",
        "UpdateButtonState",
        spec["start_apply"],
        spec["start_io"],
        spec["fail_apply"],
        spec["fail_io"],
    )
    extracted = "\n".join(_extract_ahk_function(ahk_env.source, fn) for fn in needed if f"\n{fn}(" in ahk_env.source)
    out_file = case_dir / "failed_io_result.json"
    start_payload = '""' if action == "save" else '"[0]"'

    harness = f"""#Requires AutoHotkey v2.0
#NoTrayIcon
#SingleInstance Off
#Include "{b64_lib}"
global G_ServerHost := "127.0.0.1"
global G_ServerPort := {port}
global G_ControllerPort := {port}
global G_ServerApiKey := "{token}"
global G_FsmTestMode := false
global G_FsmDispatching := false
global FSM_LOADING := "LOADING", FSM_IDLE := "IDLE", FSM_SAVING := "SAVING"
global FSM_RELOADING := "RELOADING", FSM_REPROCESSING := "REPROCESSING"
global FSM_RETEXTING := "RETEXTING", FSM_EXPORTING := "EXPORTING"
global FSM_CLOSING := "CLOSING", FSM_ERROR := "ERROR"
global EV_SAVE_CLICK := "EV_SAVE_CLICK", EV_SAVE_SUCCESS := "EV_SAVE_SUCCESS", EV_SAVE_FAILED := "EV_SAVE_FAILED"
global EV_EXPORT_CLICK := "EV_EXPORT_CLICK", EV_EXPORT_DONE := "EV_EXPORT_DONE", EV_EXPORT_FAILED := "EV_EXPORT_FAILED"
global EV_RETEXT_CLICK := "EV_RETEXT_CLICK", EV_RETEXT_DONE := "EV_RETEXT_DONE", EV_RETEXT_FAILED := "EV_RETEXT_FAILED"
global EV_REPROCESS_CLICK := "EV_REPROCESS_CLICK", EV_REPROCESS_DONE := "EV_REPROCESS_DONE"
global EV_REPROCESS_FAILED := "EV_REPROCESS_FAILED"
global G_DeskPythonPath := "fake-python"
global G_DeskScriptPath := "fake-desk.py"
global G_LastControllerError := ""
global G_CliCount := 0
global G_Modals := []

global G_FSM_TRANSITIONS := Map(
    FSM_IDLE, Map(
        {spec["start_ev"]}, {{ nextState: {spec["state"]}, apply: "{spec["start_apply"]}", io: "{spec["start_io"]}" }}
    ),
    {spec["state"]}, Map(
        {spec["fail_ev"]}, {{ nextState: FSM_IDLE, apply: "{spec["fail_apply"]}", io: "{spec["fail_io"]}" }}
    )
)

class FakeBrowser {{
    captureSaveSnapshot() {{
        return '[{{"row_id":0,"sentence_idx":1,"token_order":0,"column":"WordSource","value":"Heim"}}]'
    }}
    abortSaveSnapshot() {{
    }}
    startPolling() {{
    }}
}}
LayoutButtons(*) {{
}}
WatchFile(*) {{
}}
WorkerWatchdogTimeout(*) {{
}}
KardenMsgBox(text, title := "Kardenwort", opts := "") {{
    global G_Modals
    G_Modals.Push({{ text: String(text), title: String(title), opts: String(opts) }})
    return "OK"
}}
RunSilent(cmd, &out, &err) {{
    global G_CliCount
    G_CliCount += 1
    out := ""
    err := "offline cli disk error"
    return {cli_exit_code}
}}

g := {{
    TextMode: "multi",
    Title: "",
    CurrentStatusText: "",
    TimerWorkerWatchdog: "",
    wb: {{document: {{parentWindow: FakeBrowser()}}}},
    ZID: "20261228153324",
    Lang: "de",
    TsvPath: A_Temp "\\unused.tsv"
}}
FsmInit(g)
g.FsmState := FSM_IDLE
g.FsmMemory["IsDirty"] := {"true" if action == "save" else "false"}
g.FsmMemory["LastError"] := "stale prior error"
FsmDispatch(g, {spec["start_ev"]}, {start_payload})

modalsJson := "["
for idx, m in G_Modals {{
    modalsJson .= (idx > 1 ? "," : "")
        . '{{"text":' JSON_Stringify(m.text)
        . ',"title":' JSON_Stringify(m.title)
        . ',"opts":' JSON_Stringify(m.opts) '}}'
}}
modalsJson .= "]"

res := '{{"cli":' G_CliCount
    . ',"fsm_state":' JSON_Stringify(g.FsmState)
    . ',"status_text":' JSON_Stringify(g.CurrentStatusText)
    . ',"title":' JSON_Stringify(g.Title)
    . ',"last_error":' JSON_Stringify(g.FsmMemory.Get("LastError", ""))
    . ',"last_outcome":' JSON_Stringify(g.FsmMemory.Get("LastDeliveryOutcome", ""))
    . ',"modals":' modalsJson '}}'
try FileDelete("{out_file}")
FileAppend(res, "{out_file}", "UTF-8-RAW")
ExitApp(0)
""" + "\n" + jp_text + "\n" + extracted

    script = case_dir / "d13_failed_io_probe.ahk"
    script.write_text(harness, encoding="utf-8")
    env = dict(os.environ)
    env["TEMP"] = str(temp_dir)
    env["TMP"] = str(temp_dir)
    proc = subprocess.run(
        [str(ahk_env.exe), "/ErrorStdOut", str(script)],
        cwd=str(temp_dir),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    parsed = json.loads(out_file.read_text(encoding="utf-8"))
    parsed["leftover_tmp"] = sorted(p.name for p in temp_dir.glob("karden_*"))
    return parsed


@pytest.mark.parametrize("action", ["save", "export", "retext", "reword"])
def test_ahk_save_admission_d13_failed_io_preserves_refused_and_uncertain_feedback(
    ahk_env: AhkEnv,
    tmp_path: Path,
    action: str,
) -> None:
    """Real Action*FailedIO + UpdateStatus + UpdateButtonState preserve refused/uncertain status & modal text."""
    spec = _D13_FAILED_IO_SPECS[action]
    mode_state: dict[str, Any] = {"mode": "409", "release": threading.Event(), "received": 0}

    class _FailedIoHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            mode_state["received"] += 1
            mode = mode_state["mode"]
            if mode == "timeout_committed":
                mode_state["release"].wait(7.0)
                return
            if mode == "200_empty_obj":
                body = b"{}"
                self.send_response(200)
            elif mode == "200_missing_session_zid":
                body = b'{"status":"success"}'
                self.send_response(200)
            else:
                body = json.dumps(
                    {"status": "error", "error_code": "ROW_STALE", "message": "stale target"}
                ).encode("utf-8")
                self.send_response(409)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: Any) -> None:
            return

    server = create_browser_test_server(_FailedIoHandler)
    server.start()
    try:
        # 1. Refused (HTTP 409 ROW_STALE): preserves refused status, LastError, and refusal modal
        mode_state["mode"] = "409"
        mode_state["received"] = 0
        ref = _d13_run_real_fsm_failed_io_probe(
            ahk_env, tmp_path / f"{action}_refused", action=action, port=server.server_port
        )
        assert mode_state["received"] == 1 and ref["cli"] == 0, (action, ref)
        assert ref["fsm_state"] == "IDLE" and ref["last_outcome"] == "refused", (action, ref)
        assert ref["status_text"] == spec["refused_status"], (action, ref)
        assert ref["title"].endswith(" - " + spec["refused_status"]), (action, ref)
        assert spec["def_fail_status"] not in ref["status_text"], (action, ref)
        assert "refused" in ref["last_error"].lower() and "HTTP 409 ROW_STALE" in ref["last_error"], (action, ref)
        assert "stale target" in ref["last_error"], (action, ref)
        assert len(ref["modals"]) == 1, (action, ref)
        assert "Refused" in ref["modals"][0]["title"] and ref["modals"][0]["opts"] == "48", (action, ref)
        assert "HTTP 409 ROW_STALE" in ref["modals"][0]["text"] and "stale target" in ref["modals"][0]["text"], ref
        assert spec["bad_modal_prefix"] not in ref["modals"][0]["text"], (action, ref)
        assert ref["leftover_tmp"] == [], (action, ref)

        # 2. Uncertain (timeout + unusable HTTP 200 + Save missing session_zid)
        unc_modes = ["timeout_committed", "200_empty_obj"]
        if action == "save":
            unc_modes.append("200_missing_session_zid")
        for unc_mode in unc_modes:
            mode_state["mode"] = unc_mode
            mode_state["received"] = 0
            mode_state["release"].clear()
            try:
                unc = _d13_run_real_fsm_failed_io_probe(
                    ahk_env, tmp_path / f"{action}_{unc_mode}", action=action, port=server.server_port
                )
            finally:
                mode_state["release"].set()
            assert mode_state["received"] == 1 and unc["cli"] == 0, (action, unc_mode, unc)
            assert unc["fsm_state"] == "IDLE" and unc["last_outcome"] == "uncertain", (action, unc_mode, unc)
            assert "uncertain" in unc["status_text"].lower() and "verify" in unc["status_text"].lower(), unc
            assert spec["def_fail_status"] not in unc["status_text"], (action, unc_mode, unc)
            assert spec["def_fail_status"] not in unc["title"], (action, unc_mode, unc)
            assert "uncertain" in unc["last_error"].lower(), (action, unc_mode, unc)
            assert len(unc["modals"]) == 1, (action, unc_mode, unc)
            assert "Warning" in unc["modals"][0]["title"] and unc["modals"][0]["opts"] == "48", unc
            assert "uncertain" in unc["modals"][0]["text"].lower(), (action, unc_mode, unc)
            assert spec["bad_modal_prefix"] not in unc["modals"][0]["text"], (action, unc_mode, unc)
            assert unc["leftover_tmp"] == [], (action, unc_mode, unc)
    finally:
        mode_state["release"].set()
        server.server_close()

    # 3. Genuine definite failure (proven offline + CLI exit 1) preserves definite failure text
    off = _d13_run_real_fsm_failed_io_probe(
        ahk_env,
        tmp_path / f"{action}_offline_fail",
        action=action,
        port=_d13_unused_loopback_port(),
        cli_exit_code=1,
    )
    assert off["cli"] == 1 and off["fsm_state"] == "IDLE" and off["last_outcome"] == "offline", (action, off)
    assert off["status_text"] == spec["def_fail_status"], (action, off)
    assert off["title"].endswith(" - " + spec["def_fail_status"]), (action, off)
    assert off["leftover_tmp"] == [], (action, off)


def _d13_run_save_ack_fsm_probe(
    ahk_env: AhkEnv,
    case_dir: Path,
    *,
    port: int,
    ack_behavior: str,
    pending_flags: dict[str, bool],
    second_manual_save: bool = False,
    token: str = AHK_TOKEN,
    cli_exit_code: int = 1,
    cli_stdout: str = "",
) -> dict[str, Any]:
    case_dir.mkdir(parents=True, exist_ok=True)
    temp_dir = case_dir / "temp"
    temp_dir.mkdir(parents=True, exist_ok=True)

    json_lib = ahk_env.native_script.parents[1] / "Lib" / "JsonParser.ahk"
    b64_lib = ahk_env.native_script.parents[1] / "Lib" / "B64Util.ahk"
    jp_text = re.sub(r"^#Requires[^\r\n]*\r?\n?", "", json_lib.read_text(encoding="utf-8-sig"))
    cli_out_file = case_dir / "cli_stdout.txt"
    cli_out_file.write_text(cli_stdout, encoding="utf-8")
    needed = (
        "FormatHttpHost",
        "BuildEndpointBaseUrl",
        "SanitizeDiagnostic",
        "ResolveControllerEndpoint",
        "_ExtractHttpErrorCode",
        "JSON_Stringify",
        "SendControllerRequest",
        "FsmInit",
        "FsmDispatch",
        "FsmLog",
        "UpdateStatus",
        "UpdateButtonState",
        "ActionSaveStartGuard",
        "ActionSaveStartApply",
        "ActionSaveStartIO",
        "ActionSaveSuccessApply",
        "ActionSaveSuccessIO",
        "ActionSaveFailedApply",
        "ActionSaveFailedIO",
    )
    extracted = "\n".join(_extract_ahk_function(ahk_env.source, fn) for fn in needed if f"\n{fn}(" in ahk_env.source)
    out_file = case_dir / "save_ack_result.json"

    pending_init = "\n".join(
        f'g.FsmMemory["{k}"] := {"true" if v else "false"}' for k, v in pending_flags.items()
    )
    second_call = 'FsmDispatch(g, EV_SAVE_CLICK)' if second_manual_save else ""

    harness = f"""#Requires AutoHotkey v2.0
#NoTrayIcon
#SingleInstance Off
#Include "{b64_lib}"
global G_ServerHost := "127.0.0.1"
global G_ServerPort := {port}
global G_ControllerPort := {port}
global G_ServerApiKey := "{token}"
global G_FsmTestMode := false
global G_FsmDispatching := false
global FSM_LOADING := "LOADING", FSM_IDLE := "IDLE", FSM_SAVING := "SAVING"
global FSM_RELOADING := "RELOADING", FSM_REPROCESSING := "REPROCESSING"
global FSM_RETEXTING := "RETEXTING", FSM_EXPORTING := "EXPORTING"
global FSM_CLOSING := "CLOSING", FSM_ERROR := "ERROR"
global EV_SAVE_CLICK := "EV_SAVE_CLICK", EV_SAVE_SUCCESS := "EV_SAVE_SUCCESS", EV_SAVE_FAILED := "EV_SAVE_FAILED"
global G_DeskPythonPath := "fake-python"
global G_DeskScriptPath := "fake-desk.py"
global G_LastControllerError := ""
global G_CliCount := 0
global G_CaptureCount := 0
global G_AckCount := 0
global G_AbortCount := 0
global G_LastAckResponse := ""
global G_CloseCalls := 0, G_ExportCalls := 0, G_RetextCalls := 0, G_ReprocessCalls := 0, G_UpdateCalls := 0
global G_Modals := []

global G_FSM_TRANSITIONS := Map(
    FSM_IDLE, Map(
        EV_SAVE_CLICK, {{ nextState: FSM_SAVING, guard: "ActionSaveStartGuard", apply: "ActionSaveStartApply",
            io: "ActionSaveStartIO" }}
    ),
    FSM_SAVING, Map(
        EV_SAVE_SUCCESS, {{ nextState: FSM_IDLE, apply: "ActionSaveSuccessApply", io: "ActionSaveSuccessIO" }},
        EV_SAVE_FAILED, {{ nextState: FSM_IDLE, apply: "ActionSaveFailedApply", io: "ActionSaveFailedIO" }}
    )
)

class FakeBrowser {{
    __New(behavior) {{
        this._behavior := behavior
        this._dirty := true
    }}
    isDirty() {{
        return this._dirty
    }}
    captureSaveSnapshot() {{
        global G_CaptureCount
        G_CaptureCount += 1
        return '[{{"row_id":0,"sentence_idx":1,"token_order":0,"column":"WordSource","value":"Heim"}}]'
    }}
    abortSaveSnapshot() {{
        global G_AbortCount
        G_AbortCount += 1
    }}
    acknowledgeSaveSnapshot(snap, resp := "") {{
        global G_AckCount, G_LastAckResponse
        G_AckCount += 1
        G_LastAckResponse := String(resp)
        if (this._behavior == "validate_response") {{
            if (resp == "") {{
                throw Error("Native save confirmation missing; changes retained")
            }}
            try {{
                parsedResp := JsonParse(resp)
            }} catch {{
                throw Error("Native save confirmation invalid; changes retained")
            }}
            if !(parsedResp is Map && parsedResp.Has("status") && JsonIsString(parsedResp["status"])
                && parsedResp["status"] == "success") {{
                throw Error("Native save failed; changes retained")
            }}
            inner := (parsedResp.Has("data") && (parsedResp["data"] is Map)) ? parsedResp["data"] : parsedResp
            if !(inner.Has("session_zid") && JsonIsString(inner["session_zid"])
                && inner["session_zid"] == "20261228153324") {{
                throw Error("Native save confirmation mismatch; changes retained")
            }}
            this._dirty := false
            return false
        }}
        if (this._behavior == "throw") {{
            throw Error("Native save confirmation mismatch; changes retained")
        }}
        if (this._behavior == "throw_then_ok") {{
            if (G_AckCount == 1) {{
                throw Error("Native save confirmation mismatch; changes retained")
            }}
            this._dirty := false
            return false
        }}
        if (this._behavior == "dirty_then_clean") {{
            if (G_AckCount == 1) {{
                return true
            }}
            this._dirty := false
            return false
        }}
        this._dirty := false
        return false
    }}
}}
LayoutButtons(*) {{
}}
ActionCloseIO(*) {{
    global G_CloseCalls
    G_CloseCalls += 1
}}
ActionExportStartIO(*) {{
    global G_ExportCalls
    G_ExportCalls += 1
}}
ActionRetextStartIO(*) {{
    global G_RetextCalls
    G_RetextCalls += 1
}}
ActionReprocessStartIO(*) {{
    global G_ReprocessCalls
    G_ReprocessCalls += 1
}}
ActionUpdateClickIO(*) {{
    global G_UpdateCalls
    G_UpdateCalls += 1
}}
KardenMsgBox(text, title := "Kardenwort", opts := "") {{
    global G_Modals
    G_Modals.Push({{ text: String(text), title: String(title), opts: String(opts) }})
    return "OK"
}}
RunSilent(cmd, &out, &err) {{
    global G_CliCount
    G_CliCount += 1
    out := FileRead("{cli_out_file}", "UTF-8-RAW")
    err := "cli stderr"
    return {cli_exit_code}
}}

g := {{
    TextMode: "multi",
    Title: "",
    CurrentStatusText: "",
    wb: {{document: {{parentWindow: FakeBrowser("{ack_behavior}")}}}},
    ZID: "20261228153324",
    Lang: "de",
    TsvPath: A_Temp "\\unused.tsv"
}}
FsmInit(g)
g.FsmState := FSM_IDLE
g.FsmMemory["IsDirty"] := true
{pending_init}
FsmDispatch(g, EV_SAVE_CLICK)
firstAckFailed := g.FsmMemory.Get("SaveAckFailed", false) ? 1 : 0
firstOutcome := g.FsmMemory.Get("LastDeliveryOutcome", "")
firstStatus := g.CurrentStatusText
firstCaptureCount := G_CaptureCount
{second_call}

modalsJson := "["
for idx, m in G_Modals {{
    modalsJson .= (idx > 1 ? "," : "")
        . '{{"text":' JSON_Stringify(m.text)
        . ',"title":' JSON_Stringify(m.title)
        . ',"opts":' JSON_Stringify(m.opts) '}}'
}}
modalsJson .= "]"

logJson := "["
if (g.HasOwnProp("StatusLog")) {{
    for idx, entry in g.StatusLog {{
        logJson .= (idx > 1 ? "," : "") JSON_Stringify(entry)
    }}
}}
logJson .= "]"

res := '{{"cli":' G_CliCount
    . ',"capture_count":' G_CaptureCount
    . ',"first_capture_count":' firstCaptureCount
    . ',"ack_count":' G_AckCount
    . ',"abort_count":' G_AbortCount
    . ',"last_ack_response":' JSON_Stringify(G_LastAckResponse)
    . ',"fsm_state":' JSON_Stringify(g.FsmState)
    . ',"is_dirty":' (g.FsmMemory.Get("IsDirty", false) ? "true" : "false")
    . ',"save_ack_failed":' (g.FsmMemory.Get("SaveAckFailed", false) ? "true" : "false")
    . ',"first_ack_failed":' (firstAckFailed ? "true" : "false")
    . ',"first_outcome":' JSON_Stringify(firstOutcome)
    . ',"first_status":' JSON_Stringify(firstStatus)
    . ',"last_outcome":' JSON_Stringify(g.FsmMemory.Get("LastDeliveryOutcome", ""))
    . ',"last_error":' JSON_Stringify(g.FsmMemory.Get("LastError", ""))
    . ',"status_text":' JSON_Stringify(g.CurrentStatusText)
    . ',"title":' JSON_Stringify(g.Title)
    . ',"pending":{{'
        . '"PendingClose":' (g.FsmMemory.Get("PendingClose", false) ? "true" : "false")
        . ',"PendingExport":' (g.FsmMemory.Get("PendingExport", false) ? "true" : "false")
        . ',"PendingRetext":' (g.FsmMemory.Get("PendingRetext", false) ? "true" : "false")
        . ',"PendingReprocess":' (g.FsmMemory.Get("PendingReprocess", false) ? "true" : "false")
        . ',"PendingUpdate":' (g.FsmMemory.Get("PendingUpdate", false) ? "true" : "false")
        . ',"PendingFocus":' (g.FsmMemory.Get("PendingFocus", false) ? "true" : "false")
    . '}}'
    . ',"chained":{{'
        . '"close":' G_CloseCalls
        . ',"export":' G_ExportCalls
        . ',"retext":' G_RetextCalls
        . ',"reprocess":' G_ReprocessCalls
        . ',"update":' G_UpdateCalls
    . '}}'
    . ',"modals":' modalsJson
    . ',"status_log":' logJson '}}'
try FileDelete("{out_file}")
FileAppend(res, "{out_file}", "UTF-8-RAW")
ExitApp(0)
""" + "\n" + jp_text + "\n" + extracted

    script = case_dir / "d13_save_ack_probe.ahk"
    script.write_text(harness, encoding="utf-8")
    env = dict(os.environ)
    env["TEMP"] = str(temp_dir)
    env["TMP"] = str(temp_dir)
    proc = subprocess.run(
        [str(ahk_env.exe), "/ErrorStdOut", str(script)],
        cwd=str(temp_dir),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    parsed = json.loads(out_file.read_text(encoding="utf-8"))
    parsed["leftover_tmp"] = sorted(p.name for p in temp_dir.glob("karden_*"))
    return parsed


def test_ahk_save_admission_d13_save_ack_failure_halts_pending_and_forbids_retry(
    ahk_env: AhkEnv,
    tmp_path: Path,
) -> None:
    """Real ActionSaveSuccessApply -> ActionSaveSuccessIO: ack throw halts Pending* with 0 EV_SAVE_CLICK retries."""
    reply_state: dict[str, Any] = {
        "body": b'{"status":"success","session_zid":"20261228153324","fingerprint":"fp-ack"}',
        "received": 0,
    }

    class _SaveAckHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            reply_state["received"] += 1
            body = reply_state["body"]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: Any) -> None:
            return

    server = create_browser_test_server(_SaveAckHandler)
    server.start()
    try:
        all_pending = {
            "PendingClose": True,
            "PendingExport": True,
            "PendingRetext": True,
            "PendingReprocess": True,
            "PendingUpdate": True,
            "PendingFocus": True,
        }

        # 1. acknowledgeSaveSnapshot throws with Pending* set -> 0 auto-retries, 0 chained actions, status preserved
        reply_state["received"] = 0
        obs_throw = _d13_run_save_ack_fsm_probe(
            ahk_env,
            tmp_path / "save_ack_throw",
            port=server.server_port,
            ack_behavior="throw",
            pending_flags=all_pending,
        )
        assert reply_state["received"] == 1 and obs_throw["capture_count"] == 1, obs_throw
        assert obs_throw["ack_count"] == 1 and obs_throw["cli"] == 0, obs_throw
        assert obs_throw["fsm_state"] == "IDLE" and obs_throw["is_dirty"] is True, obs_throw
        assert obs_throw["save_ack_failed"] is True and obs_throw["last_outcome"] == "uncertain", obs_throw
        assert obs_throw["status_text"] == "Save acknowledgment failed; changes retained", obs_throw
        assert obs_throw["title"].endswith(" - Save acknowledgment failed; changes retained"), obs_throw
        assert all("Submitted changes saved" not in entry for entry in obs_throw["status_log"]), obs_throw
        assert not any(obs_throw["pending"].values()), obs_throw
        assert obs_throw["chained"] == {"close": 0, "export": 0, "retext": 0, "reprocess": 0, "update": 0}, obs_throw
        assert "Native save confirmation mismatch" in obs_throw["last_error"], obs_throw
        assert len(obs_throw["modals"]) == 1 and "Warning" in obs_throw["modals"][0]["title"], obs_throw
        assert "Native save confirmation mismatch" in obs_throw["modals"][0]["text"], obs_throw

        # 2. Fresh manual Save after failed ack cleanly resets SaveAckFailed and completes
        reply_state["received"] = 0
        obs_reset = _d13_run_save_ack_fsm_probe(
            ahk_env,
            tmp_path / "save_ack_reset",
            port=server.server_port,
            ack_behavior="throw_then_ok",
            pending_flags={"PendingExport": True},
            second_manual_save=True,
        )
        assert obs_reset["first_capture_count"] == 1 and obs_reset["first_ack_failed"] is True, obs_reset
        assert obs_reset["first_outcome"] == "uncertain", obs_reset
        assert obs_reset["first_status"] == "Save acknowledgment failed; changes retained", obs_reset
        assert reply_state["received"] == 2 and obs_reset["capture_count"] == 2 and obs_reset["ack_count"] == 2
        assert obs_reset["save_ack_failed"] is False and obs_reset["last_outcome"] == "ok", obs_reset
        assert obs_reset["is_dirty"] is False and obs_reset["last_error"] == "", obs_reset
        assert obs_reset["chained"]["export"] == 0 and obs_reset["chained"]["update"] == 1, obs_reset

        # 3. HTTP 200 missing session_zid rejected in ActionSaveStartIO before EV_SAVE_SUCCESS
        reply_state["body"] = b'{"status":"success"}'
        reply_state["received"] = 0
        obs_missing = _d13_run_save_ack_fsm_probe(
            ahk_env,
            tmp_path / "save_missing_session_zid",
            port=server.server_port,
            ack_behavior="throw",
            pending_flags={"PendingClose": True, "PendingExport": True},
        )
        assert reply_state["received"] == 1 and obs_missing["ack_count"] == 0 and obs_missing["abort_count"] == 1
        assert obs_missing["cli"] == 0 and obs_missing["fsm_state"] == "IDLE", obs_missing
        assert obs_missing["last_outcome"] == "uncertain", obs_missing
        assert obs_missing["status_text"] == "Save outcome uncertain; verify state before retrying", obs_missing
        assert not any(obs_missing["pending"].values()), obs_missing
        assert obs_missing["chained"] == {"close": 0, "export": 0, "retext": 0, "reprocess": 0, "update": 0}
        assert len(obs_missing["modals"]) == 1 and "Warning" in obs_missing["modals"][0]["title"], obs_missing

        # 4. Control: genuine newer edits (ack returns true) still chain PendingClose cleanly
        reply_state["body"] = b'{"status":"success","session_zid":"20261228153324","fingerprint":"fp-ack-2"}'
        reply_state["received"] = 0
        obs_ctrl = _d13_run_save_ack_fsm_probe(
            ahk_env,
            tmp_path / "save_ack_newer_edits_ctrl",
            port=server.server_port,
            ack_behavior="dirty_then_clean",
            pending_flags={"PendingClose": True},
        )
        assert reply_state["received"] == 2 and obs_ctrl["capture_count"] == 2 and obs_ctrl["ack_count"] == 2
        assert obs_ctrl["save_ack_failed"] is False and obs_ctrl["is_dirty"] is False, obs_ctrl
        assert obs_ctrl["chained"]["close"] == 1, obs_ctrl
        assert any("Submitted changes saved; newer changes remain pending" in s for s in obs_ctrl["status_log"])
    finally:
        server.server_close()


def test_ahk_save_admission_d13_offline_cli_save_plain_json_ack_and_malformed_controls(
    ahk_env: AhkEnv,
    tmp_path: Path,
) -> None:
    """Real B64Util.ahk + FSM: offline cmd_edit_save plain JSON acknowledges cleanly; empty/malformed fails closed."""
    closed_port = _d13_unused_loopback_port()

    # 1. Plain JSON cmd_edit_save stdout passes intact through ActionSaveStartIO -> acknowledgeSaveSnapshot
    plain_json = '{"status":"success","session_zid":"20261228153324","fingerprint":"fp-cli"}\r\n'
    obs_ok = _d13_run_save_ack_fsm_probe(
        ahk_env,
        tmp_path / "offline_cli_plain_json",
        port=closed_port,
        ack_behavior="validate_response",
        pending_flags={},
        cli_exit_code=0,
        cli_stdout=plain_json,
    )
    assert obs_ok["cli"] == 1 and obs_ok["capture_count"] == 1 and obs_ok["ack_count"] == 1, obs_ok
    assert obs_ok["abort_count"] == 0 and obs_ok["is_dirty"] is False and obs_ok["save_ack_failed"] is False, obs_ok
    assert obs_ok["last_outcome"] == "ok" and obs_ok["last_error"] == "", obs_ok
    assert obs_ok["chained"]["update"] == 1 and obs_ok["modals"] == [] and obs_ok["leftover_tmp"] == [], obs_ok
    parsed_ack = json.loads(obs_ok["last_ack_response"])
    assert parsed_ack == {"status": "success", "session_zid": "20261228153324", "fingerprint": "fp-cli"}, parsed_ack

    # 2. Backward-compat control: Base64-encoded JSON decodes via real Lib\B64Util.ahk and acknowledges cleanly
    b64_json = base64.b64encode(
        b'{"status":"success","session_zid":"20261228153324","fingerprint":"fp-b64"}'
    ).decode("ascii")
    obs_b64 = _d13_run_save_ack_fsm_probe(
        ahk_env,
        tmp_path / "offline_cli_b64_json",
        port=closed_port,
        ack_behavior="validate_response",
        pending_flags={},
        cli_exit_code=0,
        cli_stdout=b64_json + "\n",
    )
    assert obs_b64["cli"] == 1 and obs_b64["ack_count"] == 1 and obs_b64["is_dirty"] is False, obs_b64
    assert obs_b64["save_ack_failed"] is False and obs_b64["last_outcome"] == "ok", obs_b64
    assert json.loads(obs_b64["last_ack_response"])["fingerprint"] == "fp-b64", obs_b64
    assert obs_b64["leftover_tmp"] == [], obs_b64

    # 3. Negative controls: CLI exits 0 with empty/whitespace/malformed/mismatched stdout -> fail closed, 0 auto-retry
    bad_cases = (
        ("empty", ""),
        ("whitespace", "   \r\n\t  "),
        ("malformed", "<html>not-json</html>"),
        ("empty_obj", "{}"),
        ("missing_zid", '{"status":"success"}'),
        ("wrong_zid", '{"status":"success","session_zid":"foreign-zid"}'),
        ("error_status", '{"status":"error","session_zid":"20261228153324"}'),
    )
    for label, bad_stdout in bad_cases:
        obs_bad = _d13_run_save_ack_fsm_probe(
            ahk_env,
            tmp_path / f"offline_cli_bad_{label}",
            port=closed_port,
            ack_behavior="validate_response",
            pending_flags={"PendingClose": True, "PendingExport": True},
            cli_exit_code=0,
            cli_stdout=bad_stdout,
        )
        assert obs_bad["cli"] == 1 and obs_bad["capture_count"] == 1, (label, obs_bad)
        assert obs_bad["ack_count"] == 0 and obs_bad["abort_count"] == 1, (label, obs_bad)
        assert obs_bad["fsm_state"] == "IDLE" and obs_bad["is_dirty"] is True, (label, obs_bad)
        assert obs_bad["last_outcome"] == "uncertain", (label, obs_bad)
        assert obs_bad["status_text"] == "Save outcome uncertain; verify state before retrying", (label, obs_bad)
        assert not any(obs_bad["pending"].values()), (label, obs_bad)
        assert obs_bad["chained"] == {"close": 0, "export": 0, "retext": 0, "reprocess": 0, "update": 0}, obs_bad
        assert len(obs_bad["modals"]) == 1 and "Warning" in obs_bad["modals"][0]["title"], (label, obs_bad)
        assert obs_bad["modals"][0]["opts"] == "48" and obs_bad["leftover_tmp"] == [], (label, obs_bad)

    # 4. Defense-in-depth: valid plain JSON CLI stdout + acknowledgeSaveSnapshot throw -> SaveAckFailed, 0 auto-retry
    obs_ack_err = _d13_run_save_ack_fsm_probe(
        ahk_env,
        tmp_path / "offline_cli_ack_throw",
        port=closed_port,
        ack_behavior="throw",
        pending_flags={"PendingClose": True, "PendingExport": True},
        cli_exit_code=0,
        cli_stdout=plain_json,
    )
    assert obs_ack_err["cli"] == 1 and obs_ack_err["capture_count"] == 1 and obs_ack_err["ack_count"] == 1
    assert obs_ack_err["is_dirty"] is True and obs_ack_err["save_ack_failed"] is True, obs_ack_err
    assert obs_ack_err["last_outcome"] == "uncertain", obs_ack_err
    assert obs_ack_err["status_text"] == "Save acknowledgment failed; changes retained", obs_ack_err
    assert not any(obs_ack_err["pending"].values()), obs_ack_err
    assert obs_ack_err["chained"] == {"close": 0, "export": 0, "retext": 0, "reprocess": 0, "update": 0}, obs_ack_err
    assert len(obs_ack_err["modals"]) == 1 and "Warning" in obs_ack_err["modals"][0]["title"], obs_ack_err
    assert obs_ack_err["leftover_tmp"] == [], obs_ack_err


_D13_DONE_IO_SPECS: dict[str, dict[str, str]] = {
    "export": {
        "state": "FSM_EXPORTING",
        "start_ev": "EV_EXPORT_CLICK",
        "done_ev": "EV_EXPORT_DONE",
        "fail_ev": "EV_EXPORT_FAILED",
        "start_apply": "ActionExportStartApply",
        "start_io": "ActionExportStartIO",
        "done_apply": "ActionExportDoneApply",
        "done_io": "ActionExportDoneIO",
        "fail_apply": "ActionExportFailedApply",
        "fail_io": "ActionExportFailedIO",
    },
    "retext": {
        "state": "FSM_RETEXTING",
        "start_ev": "EV_RETEXT_CLICK",
        "done_ev": "EV_RETEXT_DONE",
        "fail_ev": "EV_RETEXT_FAILED",
        "start_apply": "ActionRetextStartApply",
        "start_io": "ActionRetextStartIO",
        "done_apply": "ActionRetextDoneApply",
        "done_io": "ActionRetextDoneIO",
        "fail_apply": "ActionRetextFailedApply",
        "fail_io": "ActionRetextFailedIO",
    },
    "reword": {
        "state": "FSM_REPROCESSING",
        "start_ev": "EV_REPROCESS_CLICK",
        "done_ev": "EV_REPROCESS_DONE",
        "fail_ev": "EV_REPROCESS_FAILED",
        "start_apply": "ActionReprocessStartApply",
        "start_io": "ActionReprocessStartIO",
        "done_apply": "ActionReprocessDoneApply",
        "done_io": "ActionReprocessDoneIO",
        "fail_apply": "ActionReprocessFailedApply",
        "fail_io": "ActionReprocessFailedIO",
    },
}


def _d13_run_done_io_fsm_probe(
    ahk_env: AhkEnv,
    case_dir: Path,
    *,
    action: str,
    port: int,
    token: str = AHK_TOKEN,
    cli_exit_code: int = 1,
    cli_stdout: str = "",
) -> dict[str, Any]:
    spec = _D13_DONE_IO_SPECS[action]
    case_dir.mkdir(parents=True, exist_ok=True)
    temp_dir = case_dir / "temp"
    temp_dir.mkdir(parents=True, exist_ok=True)

    json_lib = ahk_env.native_script.parents[1] / "Lib" / "JsonParser.ahk"
    b64_lib = ahk_env.native_script.parents[1] / "Lib" / "B64Util.ahk"
    jp_text = re.sub(r"^#Requires[^\r\n]*\r?\n?", "", json_lib.read_text(encoding="utf-8-sig"))
    cli_out_file = case_dir / "cli_stdout.txt"
    cli_out_file.write_text(cli_stdout, encoding="utf-8")
    needed = (
        "FormatHttpHost",
        "BuildEndpointBaseUrl",
        "SanitizeDiagnostic",
        "ResolveControllerEndpoint",
        "_ExtractHttpErrorCode",
        "JSON_Stringify",
        "SendControllerRequest",
        "FsmInit",
        "FsmDispatch",
        "FsmLog",
        "UpdateStatus",
        "UpdateButtonState",
        spec["start_apply"],
        spec["start_io"],
        spec["done_apply"],
        spec["done_io"],
        spec["fail_apply"],
        spec["fail_io"],
    )
    extracted = "\n".join(_extract_ahk_function(ahk_env.source, fn) for fn in needed if f"\n{fn}(" in ahk_env.source)
    out_file = case_dir / "done_io_result.json"

    harness = f"""#Requires AutoHotkey v2.0
#NoTrayIcon
#SingleInstance Off
#Include "{b64_lib}"
global G_ServerHost := "127.0.0.1"
global G_ServerPort := {port}
global G_ControllerPort := {port}
global G_ServerApiKey := "{token}"
global G_FsmTestMode := false
global G_FsmDispatching := false
global G_ShowInfoWindows := true
global FSM_LOADING := "LOADING", FSM_IDLE := "IDLE", FSM_SAVING := "SAVING"
global FSM_RELOADING := "RELOADING", FSM_REPROCESSING := "REPROCESSING"
global FSM_RETEXTING := "RETEXTING", FSM_EXPORTING := "EXPORTING"
global FSM_CLOSING := "CLOSING", FSM_ERROR := "ERROR"
global EV_SAVE_CLICK := "EV_SAVE_CLICK"
global EV_EXPORT_CLICK := "EV_EXPORT_CLICK", EV_EXPORT_DONE := "EV_EXPORT_DONE", EV_EXPORT_FAILED := "EV_EXPORT_FAILED"
global EV_RETEXT_CLICK := "EV_RETEXT_CLICK", EV_RETEXT_DONE := "EV_RETEXT_DONE", EV_RETEXT_FAILED := "EV_RETEXT_FAILED"
global EV_REPROCESS_CLICK := "EV_REPROCESS_CLICK", EV_REPROCESS_DONE := "EV_REPROCESS_DONE"
global EV_REPROCESS_FAILED := "EV_REPROCESS_FAILED"
global G_DeskPythonPath := "fake-python"
global G_DeskScriptPath := "fake-desk.py"
global G_LastControllerError := ""
global G_CliCount := 0
global G_WatcherCalls := 0
global G_WatcherLog := ""
global G_WatcherPid := 0
global G_Modals := []

global G_FSM_TRANSITIONS := Map(
    FSM_IDLE, Map(
        {spec["start_ev"]}, {{ nextState: {spec["state"]}, apply: "{spec["start_apply"]}", io: "{spec["start_io"]}" }}
    ),
    {spec["state"]}, Map(
        {spec["done_ev"]}, {{ nextState: FSM_IDLE, apply: "{spec["done_apply"]}", io: "{spec["done_io"]}" }},
        {spec["fail_ev"]}, {{ nextState: FSM_IDLE, apply: "{spec["fail_apply"]}", io: "{spec["fail_io"]}" }}
    )
)

class FakeBrowser {{
    startPolling() {{
    }}
}}
LayoutButtons(*) {{
}}
WatchFile(*) {{
}}
WorkerWatchdogTimeout(*) {{
}}
StartImportWatcher(g, logPath, pid := 0) {{
    global G_WatcherCalls, G_WatcherLog, G_WatcherPid
    G_WatcherCalls += 1
    G_WatcherLog := String(logPath)
    G_WatcherPid := Integer(pid)
}}
KardenMsgBox(text, title := "Kardenwort", opts := "") {{
    global G_Modals
    G_Modals.Push({{ text: String(text), title: String(title), opts: String(opts) }})
    return "OK"
}}
RunSilent(cmd, &out, &err) {{
    global G_CliCount
    G_CliCount += 1
    out := FileRead("{cli_out_file}", "UTF-8-RAW")
    err := "cli stderr"
    return {cli_exit_code}
}}

g := {{
    TextMode: "multi",
    Title: "",
    CurrentStatusText: "",
    TimerWorkerWatchdog: "",
    wb: {{document: {{parentWindow: FakeBrowser()}}}},
    ZID: "20261228153324",
    Lang: "de",
    TsvPath: A_Temp "\\unused.tsv"
}}
FsmInit(g)
g.FsmState := FSM_IDLE
g.FsmMemory["IsDirty"] := false
FsmDispatch(g, {spec["start_ev"]}, "[0]")

modalsJson := "["
for idx, m in G_Modals {{
    modalsJson .= (idx > 1 ? "," : "")
        . '{{"text":' JSON_Stringify(m.text)
        . ',"title":' JSON_Stringify(m.title)
        . ',"opts":' JSON_Stringify(m.opts) '}}'
}}
modalsJson .= "]"

logJson := "["
if (g.HasOwnProp("StatusLog")) {{
    for idx, entry in g.StatusLog {{
        logJson .= (idx > 1 ? "," : "") JSON_Stringify(entry)
    }}
}}
logJson .= "]"

res := '{{"cli":' G_CliCount
    . ',"fsm_state":' JSON_Stringify(g.FsmState)
    . ',"status_text":' JSON_Stringify(g.CurrentStatusText)
    . ',"title":' JSON_Stringify(g.Title)
    . ',"active_retext":' (g.FsmMemory.Get("ActiveRetext", false) ? "true" : "false")
    . ',"active_reprocess":' (g.FsmMemory.Get("ActiveReprocess", false) ? "true" : "false")
    . ',"watcher_calls":' G_WatcherCalls
    . ',"watcher_log":' JSON_Stringify(G_WatcherLog)
    . ',"watcher_pid":' G_WatcherPid
    . ',"modals":' modalsJson
    . ',"status_log":' logJson '}}'
try FileDelete("{out_file}")
FileAppend(res, "{out_file}", "UTF-8-RAW")
ExitApp(0)
""" + "\n" + jp_text + "\n" + extracted

    script = case_dir / "d13_done_io_probe.ahk"
    script.write_text(harness, encoding="utf-8")
    env = dict(os.environ)
    env["TEMP"] = str(temp_dir)
    env["TMP"] = str(temp_dir)
    proc = subprocess.run(
        [str(ahk_env.exe), "/ErrorStdOut", str(script)],
        cwd=str(temp_dir),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    parsed = json.loads(out_file.read_text(encoding="utf-8"))
    parsed["leftover_tmp"] = sorted(p.name for p in temp_dir.glob("karden_*"))
    return parsed


@pytest.mark.parametrize("action", ["export", "retext", "reword"])
def test_ahk_save_admission_d13_async_started_preserves_pending_status(
    ahk_env: AhkEnv,
    tmp_path: Path,
    action: str,
) -> None:
    """Real Action*DoneApply/IO: HTTP 200 with status=success + *_started=true keeps pending status (not complete)."""
    async_bodies = {
        "export": {
            "status": "success",
            "session_zid": "20261228153324",
            "delivery_state": "import_started",
            "import_started": True,
            "pid": 4321,
            "log": "fake.log",
        },
        "retext": {
            "status": "success",
            "session_zid": "20261228153324",
            "retext_started": True,
        },
        "reword": {
            "status": "success",
            "session_zid": "20261228153324",
            "reword_started": True,
        },
    }
    sync_bodies = {
        "export": {
            "status": "success",
            "session_zid": "20261228153324",
            "delivery_state": "import_complete",
            "import_started": False,
        },
        "retext": {
            "status": "success",
            "session_zid": "20261228153324",
            "retext_started": False,
        },
        "reword": {
            "status": "success",
            "session_zid": "20261228153324",
            "reword_started": False,
        },
    }
    reply_state: dict[str, Any] = {"body": json.dumps(async_bodies[action]).encode("utf-8"), "received": 0}

    class _DoneHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            reply_state["received"] += 1
            body = reply_state["body"]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: Any) -> None:
            return

    server = create_browser_test_server(_DoneHandler)
    server.start()
    try:
        # 1. HTTP 200 with BOTH status=success AND *_started=true -> distinct pending/started state
        obs_async = _d13_run_done_io_fsm_probe(
            ahk_env, tmp_path / f"{action}_http_async", action=action, port=server.server_port
        )
        assert reply_state["received"] == 1 and obs_async["cli"] == 0, (action, obs_async)
        assert obs_async["fsm_state"] == "IDLE" and obs_async["leftover_tmp"] == [], (action, obs_async)
        if action == "export":
            assert obs_async["status_text"] == "Exporting to Anki in background...", obs_async
            assert obs_async["title"].endswith(" - Exporting to Anki in background..."), obs_async
            assert obs_async["watcher_calls"] == 1 and obs_async["watcher_pid"] == 4321, obs_async
            assert obs_async["watcher_log"] == "fake.log" and obs_async["modals"] == [], obs_async
        elif action == "retext":
            assert obs_async["active_retext"] is True, obs_async
            assert obs_async["status_text"] == "Re-texting...", obs_async
            assert "complete" not in obs_async["status_text"].lower(), obs_async
            assert "complete" not in obs_async["title"].lower(), obs_async
        else:
            assert obs_async["active_reprocess"] is True, obs_async
            assert "re-processing" in obs_async["status_text"].lower(), obs_async
            assert "complete" not in obs_async["status_text"].lower(), obs_async
            assert "complete" not in obs_async["title"].lower(), obs_async
            assert any("Re-processing started" in s for s in obs_async["status_log"]), obs_async

        # 2. Control: synchronous completion (status=success, *_started=false) reports completed status
        reply_state["body"] = json.dumps(sync_bodies[action]).encode("utf-8")
        reply_state["received"] = 0
        obs_sync = _d13_run_done_io_fsm_probe(
            ahk_env, tmp_path / f"{action}_http_sync", action=action, port=server.server_port
        )
        assert reply_state["received"] == 1 and obs_sync["cli"] == 0, (action, obs_sync)
        if action == "export":
            assert obs_sync["status_text"] == "Ready" and obs_sync["watcher_calls"] == 0, obs_sync
            assert len(obs_sync["modals"]) == 1 and "Favorites exported." in obs_sync["modals"][0]["text"], obs_sync
        elif action == "retext":
            assert obs_sync["active_retext"] is False and obs_sync["status_text"] == "Re-text complete", obs_sync
        else:
            assert obs_sync["active_reprocess"] is False and obs_sync["status_text"] == "Re-process complete", obs_sync
    finally:
        server.server_close()

    # 3. Offline CLI async-started control preserves pending status too
    cli_async_json = {
        "export": (
            '{"status":"success","import_started":true,'
            '"delivery_state":"import_started","pid":777,"log":"c.log"}'
        ),
        "retext": '{"status":"success","retext_started":true}',
        "reword": '{"status":"success","reprocess_started":true}',
    }[action]
    obs_cli = _d13_run_done_io_fsm_probe(
        ahk_env,
        tmp_path / f"{action}_cli_async",
        action=action,
        port=_d13_unused_loopback_port(),
        cli_exit_code=0,
        cli_stdout=cli_async_json + "\n",
    )
    assert obs_cli["cli"] == 1 and obs_cli["fsm_state"] == "IDLE" and obs_cli["leftover_tmp"] == [], obs_cli
    if action == "export":
        assert obs_cli["status_text"] == "Exporting to Anki in background...", obs_cli
        assert obs_cli["watcher_calls"] == 1 and obs_cli["watcher_pid"] == 777, obs_cli
    elif action == "retext":
        assert obs_cli["active_retext"] is True and obs_cli["status_text"] == "Re-texting...", obs_cli
    else:
        assert obs_cli["active_reprocess"] is True and "re-processing" in obs_cli["status_text"].lower(), obs_cli
        assert "complete" not in obs_cli["status_text"].lower(), obs_cli
