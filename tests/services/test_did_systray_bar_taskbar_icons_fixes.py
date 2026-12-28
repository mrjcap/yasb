# pyright: reportPrivateUsage=false

from __future__ import annotations

import ctypes
import gc
import json
import os
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent, QMetaObject, QObject, QTimer, pyqtSignal
from PyQt6.QtGui import QGuiApplication, QImage
from PyQt6.QtQml import QQmlEngine

from core.bar import window as bar_window_mod
from core.bar.appbar import AppBarManager
from core.bar.autohide import AutoHideManager
from core.bar.window import BarWindow
from core.events.win32 import WinEvent
from core.qml_types import register_qml_types
from core.services.systray import model as model_mod
from core.services.systray import systray as systray_mod
from core.services.systray import systray_hook as hook_mod
from core.services.systray.model import SystrayModel
from core.services.systray.systray import SystrayIcons, TrayIcon
from core.services.systray.systray_hook import REATTACH_MESSAGE_NAME, SystrayHook
from core.services.systray.utils import IconData
from core.services.taskbar import apps as apps_mod
from core.services.taskbar import jump_list as jump_list_mod
from core.services.taskbar import window_manager as wm_mod
from core.services.taskbar.apps import OpenWindows, TaskbarApps
from core.services.taskbar.pin_manager import PinManager
from core.services.taskbar.window_manager import TaskbarWindowManager
from core.utils.icons import service as icon_service_mod
from core.utils.icons.service import IconService
from core.utils.icons.sources import ProcessIcon
from core.utils.win32.bindings.kernel32 import ProcessEntry
from core.validation.bar import BarConfig
from settings import QML_IMPORT_PATH
from tests.bar.conftest import FakeAppBar
from tests.support.qt import wait

RPC_E_CHANGED_MODE = -2147417850
TRAYHOOK_CPP = Path(__file__).resolve().parents[2] / "src" / "core" / "services" / "systray" / "hook" / "trayhook.cpp"

type MakeBar = Callable[..., BarWindow]


def _const[T](value: T) -> Callable[..., T]:
    def _fn(*_args: object, **_kwargs: object) -> T:
        return value

    return _fn


@pytest.fixture
def make_bar(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> Iterator[MakeBar]:
    def noop_register(_self: AppBarManager, _hwnd: int, _bar: BarWindow) -> None:
        return None

    def noop_unregister(_self: AppBarManager, _hwnd: int) -> None:
        return None

    monkeypatch.setattr(bar_window_mod.app_bar, "Win32AppBar", FakeAppBar)
    monkeypatch.setattr(AppBarManager, "register_bar", noop_register)
    monkeypatch.setattr(AppBarManager, "unregister_bar", noop_unregister)
    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    bars: list[BarWindow] = []

    def make(**config: Any) -> BarWindow:
        screen = QGuiApplication.primaryScreen()
        assert screen is not None
        bar = BarWindow(engine, "did-bar", screen, BarConfig.model_validate({"thickness": 30, **config}))
        bars.append(bar)
        return bar

    yield make
    for bar in bars:
        if not sip.isdeleted(bar):
            bar.close()
            bar.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    sip.delete(engine)


# ---------------------------------------------------------------------------
# DID-18 (B2-1, B2-2, B2-3, B2-4): trayhook.cpp + systray_hook.py
# ---------------------------------------------------------------------------


def test_did18_trayhook_cpp_guards_copydata_active_calls_and_reattach() -> None:
    source = TRAYHOOK_CPP.read_text(encoding="utf-8")

    # B2-3: SendCopyDataToPipe validates pcds, lpData, and cbData >= sizeof(SHELLTRAYDATA)
    assert "!pcds || !pcds->lpData || pcds->cbData < sizeof(SHELLTRAYDATA)" in source

    # B2-2: RAII g_ActiveCalls tracking, WM_NCDESTROY ordering, WatchdogThread drain + grace
    assert "g_ActiveCalls" in source
    assert "InterlockedIncrement(&g_ActiveCalls)" in source
    assert "InterlockedDecrement(&g_ActiveCalls)" in source
    assert "Sleep(50);" in source
    ncdestroy_block = source.split("if (uMsg == WM_NCDESTROY)", 1)[1].split("if (InterlockedCompareExchange", 1)[0]
    assert ncdestroy_block.index("CallWindowProc") < ncdestroy_block.index("InterlockedExchangePointer")

    # B2-1: Registered WM_YASB_REATTACH message & double-init protection
    assert 'RegisterWindowMessageW(L"YASB_TrayHook_Reattach")' in source
    assert "WM_YASB_REATTACH" in source
    assert "g_InitRunning" in source
    assert "g_WatchdogRunning" in source


def test_did18_systray_hook_posts_reattach_after_disconnect_when_dll_loaded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, Any]] = []

    hook = SystrayHook.__new__(SystrayHook)
    hook._running = True
    hook._state_lock = threading.Lock()
    hook._stop_event = threading.Event()
    hook._h_hook = 0
    hook._dll_already_loaded = True
    hook._explorer_pid = 4321

    def disconnect(pipe: int) -> bool:
        events.append(("disconnect", pipe))
        return True

    def find_tray(pid: int) -> int:
        return 9999 if pid == 4321 else 0

    def register_msg(name: str) -> int:
        return 0xC420 if name == REATTACH_MESSAGE_NAME else 0

    def post_msg(hwnd: int, msg: int, w: int, l: int) -> int:
        events.append(("post", (hwnd, msg, w, l)))
        return 1

    monkeypatch.setattr(hook, "_connect_pipe", _const(False))
    monkeypatch.setattr(hook_mod, "DisconnectNamedPipe", disconnect)
    monkeypatch.setattr(hook_mod, "_find_shell_tray_hwnd", find_tray)
    monkeypatch.setattr(hook_mod, "RegisterWindowMessage", register_msg)
    monkeypatch.setattr(hook_mod, "PostMessage", post_msg)

    buf = ctypes.create_string_buffer(64)
    reattached = hook._run_pipe_session(777, 1, buf)

    assert reattached is True
    assert events == [("disconnect", 777), ("post", (9999, 0xC420, 0, 0))]

    # Fresh injection (_dll_already_loaded=False) does NOT post reattach on connect timeout
    events.clear()
    hook._dll_already_loaded = False
    assert hook._run_pipe_session(777, 1, buf) is False
    assert events == [("disconnect", 777)]

    # Stopping during _connect_pipe does NOT post reattach even when DLL was already loaded
    events.clear()
    hook._dll_already_loaded = True

    def stop_during_connect(pipe: int, h_event: int) -> bool:
        hook._running = False
        return False

    monkeypatch.setattr(hook, "_connect_pipe", stop_during_connect)
    assert hook._run_pipe_session(777, 1, buf) is False
    assert events == [("disconnect", 777)]


# ---------------------------------------------------------------------------
# DID-19 (C1-1 Python, C1-8, A2-15): SystrayModel + SystrayIcons
# ---------------------------------------------------------------------------


def test_did19_systray_model_save_state_slot_atomic_and_oserror_safe(
    qapp: QGuiApplication,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    state_file = tmp_path / "SCREEN.json"
    monkeypatch.setattr(model_mod, "app_data_path", _const(state_file))
    monkeypatch.setattr(model_mod, "screen_id", _const("SCREEN"))

    icon_a = TrayIcon(
        1,
        IconData(
            hWnd=101,
            uID=1,
            exe="app.exe",
            exe_path=r"C:\app.exe",
            icon_image=QImage(16, 16, QImage.Format.Format_ARGB32),
        ),
    )

    model = SystrayModel()
    try:
        model._start_timer.stop()
        model._tray = object()  # type: ignore[assignment]
        model._screen_id = "SCREEN"
        model._pinned = [icon_a]
        model._unpinned = []
        model._state = {}
        model._loaded_state = {}

        # 1) saveState() is an invokable QML slot and persists atomically via os.replace
        meta = model.metaObject()
        assert meta is not None and meta.indexOfSlot("saveState()") >= 0

        real_replace = os.replace
        replace_calls: list[tuple[Path, Path]] = []

        def spy_replace(src: Any, dst: Any) -> None:
            replace_calls.append((Path(src), Path(dst)))
            real_replace(src, dst)

        monkeypatch.setattr(model_mod.os, "replace", spy_replace)
        QMetaObject.invokeMethod(model, "saveState")
        assert len(replace_calls) == 1
        assert replace_calls[0][1] == state_file
        assert json.loads(state_file.read_text(encoding="utf-8"))[r"C:\app.exe"] == {"is_pinned": True, "index": 0}
        assert list(tmp_path.glob("*.tmp")) == []

        # 2) OSError during os.replace does NOT raise, preserves existing file, cleans temp file, and keeps state dirty
        model._pinned.clear()
        model._unpinned.append(icon_a)

        def fail_replace(_src: Any, _dst: Any) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(model_mod.os, "replace", fail_replace)
        with caplog.at_level("WARNING"):
            model.saveState()

        assert "State file save error" in caplog.text
        assert json.loads(state_file.read_text(encoding="utf-8"))[r"C:\app.exe"] == {"is_pinned": True, "index": 0}
        assert list(tmp_path.glob("*.tmp")) == []

        # 3) Once os.replace recovers, dirty state is saved cleanly on retry
        monkeypatch.setattr(model_mod.os, "replace", real_replace)
        model.saveState()
        assert json.loads(state_file.read_text(encoding="utf-8"))[r"C:\app.exe"] == {"is_pinned": False, "index": 0}

        # 4) OSError on reading existing file in _load_state() logs warning and does not raise
        def fail_open(*_args: Any, **_kwargs: Any) -> Any:
            raise PermissionError("locked by antivirus")

        monkeypatch.setattr("builtins.open", fail_open)
        model._load_state()
        assert model._state == {}
    finally:
        sip.delete(model)


def test_did19_systray_icons_stop_stops_timers_and_blocks_late_broadcast(
    qapp: QGuiApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeClient(QObject):
        update_icons = pyqtSignal()
        icon_modified = pyqtSignal(object)
        icon_deleted = pyqtSignal(object)

        def __init__(self) -> None:
            super().__init__()
            self.destroyed_called = False

        def run(self) -> None:
            pass

        def destroy(self) -> None:
            self.destroyed_called = True

    class NoopThread(QObject):
        def __init__(self, client: Any, name: str) -> None:
            super().__init__()
            self.client = client
            self.name = name

        def start(self) -> None:
            pass

        def isRunning(self) -> bool:
            return False

        def wait(self, _ms: int = 0) -> bool:
            return True

    broadcasts: list[int] = []

    def record_broadcast() -> None:
        broadcasts.append(1)

    monkeypatch.setattr(systray_mod, "SystrayMonitor", FakeClient)
    monkeypatch.setattr(systray_mod, "_ClientThread", NoopThread)
    monkeypatch.setattr(systray_mod, "broadcast_taskbar_created", record_broadcast)
    monkeypatch.setattr(SystrayIcons, "_instance", None)

    icons = SystrayIcons(use_hook=False)
    try:
        icons._client.update_icons.emit()
        assert icons._refresh_timer.isActive()
        assert icons._check_timer.isActive()

        icons._stop()
        assert not icons._refresh_timer.isActive()
        assert not icons._check_timer.isActive()

        # Late update_icons signal after _stop() must not re-arm _refresh_timer
        icons._client.update_icons.emit()
        assert not icons._refresh_timer.isActive()
        wait(260)
        assert broadcasts == []
    finally:
        sip.delete(icons)
        SystrayIcons._instance = None


# ---------------------------------------------------------------------------
# DID-20 (A2-1, A2-10, B2-8): autohide.py + window.py + appbar.py
# ---------------------------------------------------------------------------


def test_did20_autohide_zone_timer_stopped_on_cleanup_and_guards_deleted_bar(
    make_bar: MakeBar,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bar = make_bar(auto_hide="always", reserve_space=False, animation={"type": "none"})
    mgr = bar.autohide_manager
    assert isinstance(mgr, AutoHideManager)
    assert mgr._zone_timer is not None
    assert mgr._zone_timer.parent() is mgr
    assert mgr._zone_timer.isActive()

    mgr.cleanup(restore_app_bar=False)
    assert not mgr._zone_timer.isActive()
    assert not mgr._enabled

    # Even if setup_detection_zone() is called directly on a deleted bar, it must not call bar.screen()
    screen_calls: list[int] = []

    def record_screen() -> None:
        screen_calls.append(1)

    monkeypatch.setattr(bar, "screen", record_screen)
    orphan_mgr = AutoHideManager(bar)
    orphan_mgr._enabled = True
    orphan_mgr._zone = object()  # type: ignore[assignment]
    bar.close()
    sip.delete(bar)
    try:
        orphan_mgr.setup_detection_zone()
        assert screen_calls == []
    finally:
        sip.delete(orphan_mgr)


def test_did20_bar_window_screenshot_guard_cli_toggle_mid_hide_and_disable_autohide(
    make_bar: MakeBar,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bar_window_mod, "SCREENSHOT_DIR", tmp_path)

    # 1) Scheduled screenshot timer is stopped on close(), and save_screenshot() returns None after close
    bar1 = make_bar(reserve_space=False, animation={"type": "none"})
    assert bar1.context is not None
    bar1.context.screenshot()
    assert bar1._screenshot_timer.isActive()
    bar1.close()
    assert not bar1._screenshot_timer.isActive()
    assert bar1.save_screenshot() is None
    wait(bar_window_mod.SCREENSHOT_DELAY_MS + 50)
    assert list(tmp_path.glob("*.png")) == []

    # 2) handle_cli("toggle", "") mid-hide animation shows bar and clears _cli_hidden
    bar2 = make_bar(reserve_space=True, animation={"type": "fade", "duration": 150})
    wait(200)
    assert bar2.isVisible()
    bar2.handle_cli("hide", "")
    wait(20)
    assert bar2._animation.is_hiding()
    assert bar2.isVisible()
    assert bar2.is_cli_hidden is True

    bar2.handle_cli("toggle", "")
    assert bar2.is_cli_hidden is False
    wait(250)
    assert bar2.isVisible()

    # 3) disable_autohide() clears _cli_hidden
    bar2._cli_hidden = True
    bar2.enable_autohide()
    bar2.disable_autohide()
    assert bar2.is_cli_hidden is False


def test_did20_appbar_reregister_skips_cli_hidden_bar(make_bar: MakeBar) -> None:
    bar = make_bar(reserve_space=True, animation={"type": "none"})
    spy = bar._app_bar
    assert isinstance(spy, FakeAppBar)

    mgr = AppBarManager()
    mgr._bars[bar.hwnd] = bar
    mgr._intended_visible[bar.hwnd] = True
    try:
        bar.handle_cli("hide", "")
        assert bar.is_cli_hidden is True
        calls_after_hide = list(spy.calls)
        assert calls_after_hide[-1] == "remove"

        # Explorer restart must NOT re-reserve AppBar space for a CLI-hidden bar
        mgr._reregister()
        assert spy.calls == calls_after_hide

        # Showing via CLI clears is_cli_hidden so subsequent Explorer restarts DO re-register
        bar.handle_cli("show", "")
        assert bar.is_cli_hidden is False
        before_rereg = len(spy.calls)
        mgr._reregister()
        assert spy.calls[before_rereg:] == ["remove", "create"]
    finally:
        mgr._bars.pop(bar.hwnd, None)
        mgr._intended_visible.pop(bar.hwnd, None)


# ---------------------------------------------------------------------------
# DID-21 (B1-3, B1-5, C1-8/C1-9/A2-13, A2-8): taskbar modules
# ---------------------------------------------------------------------------


class _FakeWindowSource(QObject):
    window_added = pyqtSignal(int, dict)
    window_removed = pyqtSignal(int, dict)
    window_updated = pyqtSignal(int, dict)
    window_monitor_changed = pyqtSignal(int, dict)
    window_minimize_changed = pyqtSignal(int, bool)

    def __init__(self) -> None:
        super().__init__()
        self.windows: dict[int, dict[str, Any]] = {}

    @staticmethod
    def _wrap(data: dict[str, Any]) -> SimpleNamespace:
        def as_dict() -> dict[str, Any]:
            return data

        return SimpleNamespace(as_dict=as_dict)

    def get_windows(self) -> dict[int, Any]:
        return {h: self._wrap(data) for h, data in self.windows.items()}

    def open(self, hwnd: int, title: str, app: str, pid: int = 5000) -> None:
        data: dict[str, Any] = {
            "hwnd": hwnd,
            "title": title,
            "app": app,
            "class_name": "AppWindow",
            "is_active": False,
            "is_flashing": False,
            "is_cloaked": False,
            "monitor_handle": 1,
            "process_name": f"{app}.exe",
            "process_pid": pid,
            "process_path": f"C:\\{app}.exe",
            "can_minimize": True,
        }
        self.windows[hwnd] = data
        self.window_added.emit(hwnd, data)

    def close(self, hwnd: int) -> None:
        self.window_removed.emit(hwnd, self.windows.pop(hwnd))


class _StubPins(PinManager):
    def load_pinned_apps(self) -> None:
        self.pinned_apps = {}
        self.pinned_order = []

    @staticmethod
    def get_app_unique_id(hwnd: int, window_data: dict[str, Any]) -> str | None:
        return window_data.get("app")

    def icon_source(self, unique_id: str, metadata: dict[str, str] | None = None) -> None:
        return None


def test_did21_apps_refocus_checks_tracked_hwnd_not_untracked_owner_base(
    qapp: QGuiApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = _FakeWindowSource()
    ow = OpenWindows(src, _StubPins())
    monkeypatch.setattr(OpenWindows, "_instance", ow)
    monkeypatch.setattr(apps_mod, "screen_monitor", _const(1))

    # Tracked WS_EX_APPWINDOW hwnd=501 has untracked hidden owner base=500
    src.open(501, "Owned AppWindow", "owned", pid=6001)
    focused: list[int] = []
    restored: list[int] = []

    def is_iconic(hwnd: int) -> bool:
        return hwnd == 500

    def resolve(hwnd: int) -> tuple[int, int]:
        return (500, 501) if hwnd == 501 else (hwnd, hwnd)

    monkeypatch.setattr(apps_mod, "IsWindow", _const(True))
    monkeypatch.setattr(apps_mod, "IsIconic", is_iconic)
    monkeypatch.setattr(apps_mod, "resolve_base_and_focus", resolve)
    monkeypatch.setattr(apps_mod, "get_window_thread_process_id", _const((1, 6001)))
    monkeypatch.setattr(apps_mod, "restore_window", restored.append)
    monkeypatch.setattr(apps_mod, "set_foreground", focused.append)

    apps = TaskbarApps()
    try:
        apps.activate(501, 6001)
        assert restored == [500]
        assert focused == [500]

        wait(20)
        # Deferred _refocus() MUST succeed because hwnd=501 is still tracked even though base=500 is not
        assert focused == [500, 501]

        # If hwnd=501 is removed before the deferred timer fires, _refocus() skips it
        focused.clear()
        apps.activate(501, 6001)
        src.close(501)
        wait(20)
        assert focused == [500]
    finally:
        sip.delete(apps)


def test_did21_pin_manager_stat_oserror_after_replace_does_not_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pins_file = tmp_path / "pins.json"
    initial = {
        "pinned_apps": {"path:C:\\app1.exe": {"title": "App 1"}},
        "pinned_order": ["path:C:\\app1.exe"],
    }
    pins_file.write_text(json.dumps(initial), encoding="utf-8")

    def fake_identifier(_h: int, _d: dict[str, Any], *, resolve_shortcut: bool = False) -> tuple[str, dict[str, str]]:
        return "path:C:\\app2.exe", {"title": "App 2"}

    monkeypatch.setattr(PinManager, "get_pinned_apps_file", staticmethod(_const(pins_file)))
    monkeypatch.setattr(PinManager, "_apps_global_cache", {"data": None, "file_path": None, "mtime": None})
    monkeypatch.setattr(PinManager, "get_app_identifier", staticmethod(fake_identifier))

    pm = PinManager()
    pm.load_pinned_apps()

    real_stat = Path.stat

    def failing_stat(self: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if self == pins_file:
            raise OSError("stat transiently unavailable")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", failing_stat)

    pinned_id = pm.pin_app(10, {"title": "App 2"})
    assert pinned_id == "path:C:\\app2.exe"
    assert pm.pinned_order == ["path:C:\\app1.exe", "path:C:\\app2.exe"]
    assert "path:C:\\app2.exe" in pm.pinned_apps
    assert PinManager._apps_global_cache["mtime"] is None
    assert json.loads(pins_file.read_text(encoding="utf-8"))["pinned_order"] == [
        "path:C:\\app1.exe",
        "path:C:\\app2.exe",
    ]


@pytest.mark.parametrize(
    ("coinit_hr", "expected_com_init", "expected_uninit_calls"),
    [
        (0, True, 1),
        (1, True, 1),
        (RPC_E_CHANGED_MODE, False, 0),
    ],
)
def test_did21_window_manager_checks_com_hresult(
    qapp: QGuiApplication,
    monkeypatch: pytest.MonkeyPatch,
    coinit_hr: int,
    expected_com_init: bool,
    expected_uninit_calls: int,
) -> None:
    fake_ole32 = MagicMock()
    fake_ole32.CoInitialize.return_value = coinit_hr
    monkeypatch.setattr(wm_mod, "ole32", fake_ole32)

    mgr = TaskbarWindowManager()
    assert mgr._com_initialized is expected_com_init
    mgr.stop()
    assert mgr._com_initialized is False
    assert fake_ole32.CoUninitialize.call_count == expected_uninit_calls


def test_did21_window_manager_guards_singleshot_callbacks_after_stop_and_delete(
    qapp: QGuiApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_ole32 = MagicMock()
    fake_ole32.CoInitialize.return_value = 0
    monkeypatch.setattr(wm_mod, "ole32", fake_ole32)

    mgr = TaskbarWindowManager()
    mgr._initialized = True
    mgr._windows[10] = SimpleNamespace(as_dict=_const({"hwnd": 10}))  # type: ignore[assignment]

    called: list[str] = []

    def rec_update(hwnd: int) -> None:
        called.append(f"update:{hwnd}")

    def rec_remove(hwnd: int) -> None:
        called.append(f"remove:{hwnd}")

    def rec_add(hwnd: int, **_kwargs: Any) -> None:
        called.append(f"add:{hwnd}")

    def rec_is_window(_hwnd: int) -> bool:
        called.append("is_window")
        return True

    def rec_minimize(hwnd: int, minimized: bool) -> None:
        called.append(f"min:{hwnd}:{minimized}")

    monkeypatch.setattr(mgr, "_update_window", rec_update)
    monkeypatch.setattr(mgr, "_remove_window", rec_remove)
    monkeypatch.setattr(mgr, "_add_window", rec_add)
    monkeypatch.setattr(wm_mod, "IsWindow", rec_is_window)
    mgr.window_minimize_changed.connect(rec_minimize)

    # Queue all singleShot delayed callbacks while initialized
    mgr._on_win_event(10, WinEvent.EventObjectShow)
    mgr._on_win_event(10, WinEvent.EventObjectHide)
    mgr._on_win_event(10, WinEvent.EventSystemMinimizeStart)
    mgr._on_win_event(10, WinEvent.EventSystemMinimizeEnd)
    mgr._try_add_window_delayed(20, delay=10)
    mgr._schedule_window_update(10)
    QTimer.singleShot(10, lambda: mgr._delayed_uwp_check(30))

    # Stop BEFORE the Qt event loop pumps any queued singleShot callbacks
    mgr.stop()
    wait(40)
    assert called == []

    # Deleting the QObject before a queued singleShot fires must not raise RuntimeError
    mgr2 = TaskbarWindowManager()
    mgr2._initialized = True
    mgr2._on_win_event(10, WinEvent.EventObjectShow)
    mgr2._try_add_window_delayed(20, delay=10)
    sip.delete(mgr2)
    wait(40)


@pytest.mark.parametrize("fail_items", [False, True])
def test_did21_jump_list_releases_com_objects_before_couninitialize(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fail_items: bool,
) -> None:
    events: list[str] = []
    folder = tmp_path / "Pinned"
    folder.mkdir()

    class FakeItem:
        def __init__(self, name: str, path: str) -> None:
            self.Name = name
            self.Path = path
            self.IsFolder = True
            self.IsFileSystem = True

        def __del__(self) -> None:
            events.append("item_released")

    class FakeItems:
        def __iter__(self) -> Iterator[FakeItem]:
            yield FakeItem("Pinned", str(folder))

        def __del__(self) -> None:
            events.append("items_released")

    class FakeNamespace:
        def Items(self) -> FakeItems:
            if fail_items:
                raise RuntimeError("COM failure")
            return FakeItems()

        def __del__(self) -> None:
            events.append("namespace_released")

    class FakeShell:
        def NameSpace(self, _target: str) -> FakeNamespace:
            return FakeNamespace()

        def __del__(self) -> None:
            events.append("shell_released")

    def fake_coinit_ok() -> int:
        events.append("coinit")
        return 0

    def fake_coinit_fail() -> int:
        events.append("coinit")
        return RPC_E_CHANGED_MODE

    def fake_couninit() -> None:
        events.append("couninit")

    def fake_dispatch(_progid: str) -> FakeShell:
        return FakeShell()

    monkeypatch.setattr(jump_list_mod, "CoInitialize", fake_coinit_ok)
    monkeypatch.setattr(jump_list_mod, "CoUninitialize", fake_couninit)
    monkeypatch.setattr(jump_list_mod, "create_dispatch", fake_dispatch)

    folders = jump_list_mod.explorer_pinned_folders()
    gc.collect()

    if fail_items:
        assert folders == []
    else:
        assert folders == [("Pinned", str(folder))]

    uninit_idx = events.index("couninit")
    assert events.index("shell_released") < uninit_idx
    assert events.index("namespace_released") < uninit_idx
    if not fail_items:
        assert events.index("items_released") < uninit_idx
        assert events.index("item_released") < uninit_idx

    # CoInitialize failure (< 0) must not call CoUninitialize
    events.clear()
    monkeypatch.setattr(jump_list_mod, "CoInitialize", fake_coinit_fail)
    jump_list_mod.explorer_pinned_folders()
    assert "couninit" not in events


# ---------------------------------------------------------------------------
# DID-22 (B2-6): IconService O(1) TTL-cached snapshot & dead-PID fast return
# ---------------------------------------------------------------------------


def test_did22_icon_service_cached_snapshot_no_enumwindows_and_dead_pid_skip(
    qapp: QGuiApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # get_process_window (EnumWindows) must no longer be imported or used by icon service
    assert not hasattr(icon_service_mod, "get_process_window")

    now = [100.0]
    snapshot_calls = 0

    def fake_snapshot() -> list[ProcessEntry]:
        nonlocal snapshot_calls
        snapshot_calls += 1
        return [ProcessEntry(7001, 100, "elevated.exe")]

    def fake_monotonic() -> float:
        return now[0]

    monkeypatch.setattr(icon_service_mod, "get_process_path", _const(None))
    monkeypatch.setattr(icon_service_mod, "snapshot_processes", fake_snapshot)
    monkeypatch.setattr(icon_service_mod.time, "monotonic", fake_monotonic)

    # Repeated queries within PROCESS_SNAPSHOT_TTL_S hit the O(1) dict cache
    assert icon_service_mod._process_owner(7001) == ("proc", 100, "elevated.exe")
    assert icon_service_mod._process_owner(7001) == ("proc", 100, "elevated.exe")
    assert icon_service_mod._process_owner(7002) is None
    assert snapshot_calls == 1

    # Advancing monotonic clock past TTL refreshes snapshot
    now[0] += icon_service_mod.PROCESS_SNAPSHOT_TTL_S + 0.1
    assert icon_service_mod._process_owner(7001) == ("proc", 100, "elevated.exe")
    assert snapshot_calls == 2

    # get_icon() for a dead ProcessIcon returns None without enqueuing a doomed background load
    monkeypatch.setattr(icon_service_mod, "CoInitialize", _const(0))
    monkeypatch.setattr(icon_service_mod, "CoUninitialize", _const(None))
    dead_pid_loads: list[Any] = []
    orig_load: Any = icon_service_mod._load

    def guarded_load(key: Any) -> Any:
        if isinstance(key, ProcessIcon) and key.pid == 7002:
            dead_pid_loads.append(key)
            raise AssertionError("_load must not be called for dead PID")
        return orig_load(key)

    monkeypatch.setattr(icon_service_mod, "_load", guarded_load)

    svc = IconService()
    try:
        result = svc.get_icon(ProcessIcon(7002), 16, 1.0)
        assert result is None
        with svc._lock:
            assert svc._waiting == {}
            assert svc._shown == set()
        wait(30)
        assert dead_pid_loads == []
    finally:
        svc._stop()
