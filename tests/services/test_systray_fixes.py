# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false

import ctypes
import json
import struct
import threading
from pathlib import Path
from uuid import UUID

import pytest
from PyQt6.QtGui import QGuiApplication, QImage

from core.services.systray import model as model_module
from core.services.systray import systray_hook as hook_module
from core.services.systray.model import IconState, SystrayModel
from core.services.systray.systray import TrayIcon
from core.services.systray.systray_hook import SystrayHook
from core.services.systray.utils import IconData
from core.utils.win32.constants import ERROR_IO_PENDING, WAIT_TIMEOUT
from core.utils.win32.structs import SHELLTRAYDATA


def test_malformed_short_copydata_payload_keeps_pipe_session_alive(
    monkeypatch: pytest.MonkeyPatch, qapp: QGuiApplication
) -> None:
    hook = SystrayHook.__new__(SystrayHook)
    hook._running = True
    hook._state_lock = threading.Lock()
    hook._h_hook = 0

    processed_after: list[bytes] = []
    disconnected: list[int] = []
    short_payload = struct.pack("=IQIIII", 2, 1, 16, 0, 0, 0) + (b"\x00" * 16)
    text_msg = struct.pack("=I", 1) + b"still alive"
    messages: list[bytes | None] = [short_payload, text_msg, None]

    def read_message(pipe: int, h_event: int, buf: ctypes.Array[ctypes.c_char]) -> bytes | None:
        msg = messages.pop(0)
        if msg is not None and msg == text_msg:
            processed_after.append(msg)
        return msg

    monkeypatch.setattr(hook_module, "DisconnectNamedPipe", lambda p: disconnected.append(p) or True)
    monkeypatch.setattr(hook, "_connect_pipe", lambda p, e: True)
    monkeypatch.setattr(hook, "_read_message", read_message)
    hook.update_icons = type("_Sig", (), {"emit": lambda self: None})()  # type: ignore[assignment]

    # Direct call must not raise ValueError
    hook._process_message(short_payload)

    buf = ctypes.create_string_buffer(64)
    hook._run_pipe_session(777, 1, buf)

    # Session continued to read the next message before normal EOF disconnect
    assert processed_after == [text_msg]
    assert disconnected == [777]


def test_truncated_rgba_icon_payload_does_not_raise(qapp: QGuiApplication) -> None:
    hook = SystrayHook.__new__(SystrayHook)
    shell_size = ctypes.sizeof(SHELLTRAYDATA)
    # Claim a 16x16 RGBA icon (1024 bytes) but only provide 8 bytes
    header = struct.pack("=IQIIII", 2, 1, shell_size, 16, 16, 8)
    payload = header + (b"\x00" * shell_size) + (b"\x00" * 8)
    hook._process_message(payload)


def test_connect_pipe_times_out_cleanly_and_drains_overlapped(monkeypatch: pytest.MonkeyPatch) -> None:
    hook = SystrayHook.__new__(SystrayHook)
    hook._running = True
    hook._state_lock = threading.Lock()
    hook._stop_event = threading.Event()
    hook._h_hook = 0

    wait_calls = 0
    cancelled: list[int] = []
    drained: list[bool] = []

    def fake_wait(handle: int, ms: int) -> int:
        nonlocal wait_calls
        wait_calls += 1
        return WAIT_TIMEOUT

    monkeypatch.setattr(hook_module, "ResetEvent", lambda e: True)
    monkeypatch.setattr(hook_module, "ConnectNamedPipe", lambda p, ov: False)
    monkeypatch.setattr(hook_module, "GetLastError", lambda: ERROR_IO_PENDING)
    monkeypatch.setattr(hook_module, "WaitForSingleObject", fake_wait)
    monkeypatch.setattr(hook_module, "CancelIoEx", lambda p, ov=None: cancelled.append(p) or True)
    monkeypatch.setattr(hook_module, "GetOverlappedResult", lambda p, ov, wait: (drained.append(wait) or True, 0))

    assert hook._connect_pipe(101, 202) is False
    assert wait_calls == hook_module.CONNECT_TIMEOUT_MS // 500
    assert cancelled == [101]
    assert drained == [True]


def test_inject_via_hook_interrupts_immediately_on_stop_event(monkeypatch: pytest.MonkeyPatch) -> None:
    stop_event = threading.Event()
    find_calls = 0

    def fake_find(pid: int) -> int:
        nonlocal find_calls
        find_calls += 1
        stop_event.set()
        return 0

    monkeypatch.setattr(hook_module, "LoadLibraryW", lambda p: 111)
    monkeypatch.setattr(hook_module, "GetProcAddress", lambda h, name: 222)
    monkeypatch.setattr(hook_module, "FreeLibrary", lambda h: True)
    monkeypatch.setattr(hook_module, "_find_shell_tray_hwnd", fake_find)

    assert hook_module._inject_via_hook("fake.dll", 1234, stop_event) == 0
    assert find_calls == 1


def test_multi_bar_about_to_quit_preserves_other_bars_pin_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, qapp: QGuiApplication
) -> None:
    state_file = tmp_path / "SCREEN.json"
    monkeypatch.setattr(model_module, "app_data_path", lambda rel: state_file)
    monkeypatch.setattr(model_module, "screen_id", lambda name: "SCREEN")

    icon_a = TrayIcon(
        1,
        IconData(
            hWnd=100,
            uID=1,
            exe="app.exe",
            exe_path=r"C:\app.exe",
            icon_image=QImage(16, 16, QImage.Format.Format_ARGB32),
        ),
    )
    state_file.write_text(json.dumps({icon_a.state_key: {"is_pinned": False, "index": 0}}), encoding="utf-8")

    def mk_bar() -> SystrayModel:
        m = SystrayModel.__new__(SystrayModel)
        m._settings = {
            "screenName": "SCREEN",
            "showBattery": True,
            "showVolume": True,
            "showNetwork": True,
            "hideIcons": [],
        }
        m._tray = object()  # type: ignore[assignment]
        m._pinned = []
        m._unpinned = []
        m._state = {}
        m._loaded_state = {}
        m._load_state()
        m._place(icon_a)
        return m

    bar1 = mk_bar()
    bar2 = mk_bar()

    # User pins icon_a on Bar 1 and saves
    bar1._unpinned.remove(icon_a)
    bar1._pinned.append(icon_a)
    bar1._save_state()
    assert json.loads(state_file.read_text(encoding="utf-8"))[icon_a.state_key]["is_pinned"] is True

    # Bar 2 saves on aboutToQuit without any local changes — must NOT clobber Bar 1
    bar2._save_state()
    assert json.loads(state_file.read_text(encoding="utf-8"))[icon_a.state_key]["is_pinned"] is True


def test_save_state_handles_corrupt_non_dict_json_safely(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, qapp: QGuiApplication
) -> None:
    state_file = tmp_path / "SCREEN.json"
    state_file.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(model_module, "app_data_path", lambda rel: state_file)
    monkeypatch.setattr(model_module, "screen_id", lambda name: "SCREEN")

    icon_a = TrayIcon(
        1,
        IconData(
            hWnd=100,
            uID=1,
            exe="app.exe",
            exe_path=r"C:\app.exe",
            icon_image=QImage(16, 16, QImage.Format.Format_ARGB32),
        ),
    )
    m = SystrayModel.__new__(SystrayModel)
    m._settings = {
        "screenName": "SCREEN",
        "showBattery": True,
        "showVolume": True,
        "showNetwork": True,
        "hideIcons": [],
    }
    m._tray = object()  # type: ignore[assignment]
    m._pinned = [icon_a]
    m._unpinned = []
    m._state = {}
    m._loaded_state = {}
    m._screen_id = "SCREEN"

    m._save_state()
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert isinstance(saved, dict)
    assert saved[icon_a.state_key] == {"is_pinned": True, "index": 0}


def test_place_and_sort_index_share_exe_path_fallback(qapp: QGuiApplication) -> None:
    guid_icon = TrayIcon(
        2,
        IconData(
            hWnd=200,
            uID=2,
            guid=UUID("11111111-1111-1111-1111-111111111111"),
            exe="tool.exe",
            exe_path=r"C:\tool.exe",
        ),
    )
    other_icon = TrayIcon(3, IconData(hWnd=300, uID=3, exe="other.exe", exe_path=r"C:\other.exe"))

    m = SystrayModel.__new__(SystrayModel)
    m._state = {
        r"C:\tool.exe": IconState(is_pinned=True, index=0),
        other_icon.state_key: IconState(is_pinned=True, index=1),
    }
    m._pinned = []
    m._unpinned = []

    m._place(guid_icon)
    assert m._sort_index(guid_icon) == 0
    m._place(other_icon)
    assert [icon.id for icon in m._pinned] == [2, 3]


def test_trayhook_cpp_formal_verification_guards() -> None:
    cpp_path = Path(__file__).resolve().parents[2] / "src/core/services/systray/hook/trayhook.cpp"
    src = cpp_path.read_text(encoding="utf-8")

    # SYSTRAY-001: tokenized WM_YASB_UNHOOK CAS handshake prevents stale unhook after timeout
    assert "static volatile LONG g_UnhookSeq = 0;" in src
    assert "static volatile LONG g_ActiveUnhookToken = 0;" in src
    assert "InterlockedCompareExchange(&g_ActiveUnhookToken, 0, token) == token" in src
    assert "PostMessageW(hTray, WM_YASB_UNHOOK, (WPARAM)token, 0)" in src

    # SYSTRAY-002: g_Detaching re-checked under g_PipeCS, no FlushFileBuffers during detach
    connect_fn = src.split("void ConnectToPipe()", 1)[1].split("bool ExtractIconRGBA", 1)[0]
    assert "EnterCriticalSection(&g_PipeCS);" in connect_fn
    assert "InterlockedCompareExchange(&g_Detaching, 0, 0) == 0 && g_hPipe == INVALID_HANDLE_VALUE" in connect_fn
    write_fn = src.split("void InternalWriteToPipe(", 1)[1].split("void SendTextToPipe", 1)[0]
    assert "InterlockedCompareExchange(&g_Detaching, 0, 0) == 0 && g_hPipe != INVALID_HANDLE_VALUE" in write_fn
    debug_fn = src.split("void DebugOutput(", 1)[1].split("// Filters out", 1)[0]
    assert "InterlockedCompareExchange(&g_Detaching, 0, 0) == 0" in debug_fn
    watchdog_fn = src.split("DWORD WINAPI WatchdogThread(", 1)[1].split("DWORD WINAPI InitThread(", 1)[0]
    assert "FlushFileBuffers(" not in watchdog_fn
    assert 'DebugOutput("[DLL] Watchdog: Host gone' not in watchdog_fn

    # SYSTRAY-003: InitThread drains active ManualSubclassProc calls before FreeLibraryAndExitThread
    init_fn = src.split("DWORD WINAPI InitThread(", 1)[1].split("LRESULT CALLBACK GetMsgProc(", 1)[0]
    assert "if (!DrainActiveCallsAndGrace())" in init_fn
    assert init_fn.index("if (!DrainActiveCallsAndGrace())") < init_fn.index("FreeLibraryAndExitThread(")


def test_run_pipe_session_requests_reattach_on_timeout_then_connects(
    monkeypatch: pytest.MonkeyPatch, qapp: QGuiApplication
) -> None:
    hook = SystrayHook.__new__(SystrayHook)
    hook._running = True
    hook._state_lock = threading.Lock()
    hook._h_hook = 42
    hook._dll_already_loaded = True
    hook.update_icons = type("_Sig", (), {"emit": lambda self: None})()  # type: ignore[assignment]

    connect_results = [False, True]
    reattach_calls: list[int] = []
    unhook_calls: list[int] = []
    disconnect_calls: list[int] = []

    monkeypatch.setattr(hook, "_connect_pipe", lambda p, e: connect_results.pop(0))
    monkeypatch.setattr(hook, "_read_message", lambda p, e, b: None)
    monkeypatch.setattr(hook, "_request_reattach", lambda: reattach_calls.append(1) or True)
    monkeypatch.setattr(hook_module, "UnhookWindowsHookEx", lambda h: unhook_calls.append(h) or True)
    monkeypatch.setattr(hook_module, "DisconnectNamedPipe", lambda p: disconnect_calls.append(p) or True)

    buf = ctypes.create_string_buffer(64)
    # First attempt times out while DLL is already loaded -> requests reattach and cleans hook handle
    assert hook._run_pipe_session(10, 20, buf) is True
    assert reattach_calls == [1]
    assert unhook_calls == [42]
    assert hook._h_hook == 0
    assert disconnect_calls == [10]

    # Second attempt connects cleanly and stops cleanly on EOF without another reattach request
    assert hook._run_pipe_session(10, 20, buf) is False
    assert reattach_calls == [1]
    assert disconnect_calls == [10, 10]
