import logging
import os
import threading
import time
from typing import Any

from PyQt6.QtCore import QCoreApplication, QObject, Qt, QThread, QTimer, pyqtSignal

from core.services.quick_launch.base_provider import BaseProvider, ProviderResult
from core.services.quick_launch.fuzzy import fuzzy_score
from core.services.quick_launch.providers.resources.icons import ICON_WINDOWS_SWITCHER
from core.services.taskbar.window_manager import TaskbarWindowManager
from core.utils.icons.service import WindowIcon
from core.utils.win32.bindings.user32 import IsIconic, IsWindow, enum_windows
from core.utils.win32.window_actions import (
    resolve_base_and_focus,
    restore_window,
    set_foreground,
    show_window,
)


class _WindowBridge(QObject):
    """GUI-thread bridge for marshaling TaskbarWindowManager rescans and COM checks."""

    refresh_requested = pyqtSignal()


class WindowSwitcherProvider(BaseProvider):
    """Switch to currently open application windows."""

    name = "window"
    display_name = "Window Switcher"
    icon = ICON_WINDOWS_SWITCHER
    input_placeholder = "Switch to window..."

    def __init__(self, config: dict[str, Any] | None = None):
        super().__init__(config)
        self.max_results = self.config.get("max_results", 50)
        self._task_manager = TaskbarWindowManager.instance()
        self._task_manager.keep_cloaked_tasks = True
        self._lock = threading.Lock()
        self._shutdown = False
        self._windows_mirror: dict[int, tuple[str, str]] = {}
        self._mirror_ready = False
        self._rescan_pending = False
        self._last_enum_time: float | None = None
        self._bridge: _WindowBridge | None = None
        self._tm_connections: list[tuple[Any, Any]] = []

        app = QCoreApplication.instance()
        if app is not None:
            bridge = _WindowBridge()
            if bridge.thread() != app.thread():
                bridge.moveToThread(app.thread())
            bridge.refresh_requested.connect(self._on_gui_refresh, Qt.ConnectionType.QueuedConnection)
            self._bridge = bridge

        self._connect_task_manager_signals()
        if self._on_gui_thread() and self._task_manager.is_initialized():
            self._refresh_mirror_on_gui_thread(rescan=False, emit_refresh=False)
        self._connect_about_to_quit()

    def _on_gui_thread(self) -> bool:
        app = QCoreApplication.instance()
        if app is None:
            return True
        return QThread.currentThread() == app.thread()

    def _connect_task_manager_signals(self) -> None:
        tm = self._task_manager
        for sig_name, slot in (
            ("window_added", self._on_tm_window_changed),
            ("window_updated", self._on_tm_window_changed),
            ("window_removed", self._on_tm_window_removed),
        ):
            sig = getattr(tm, sig_name, None)
            if sig is not None and hasattr(sig, "connect"):
                try:
                    sig.connect(slot)
                    self._tm_connections.append((sig, slot))
                except Exception:
                    pass

    def _on_tm_window_changed(self, hwnd: int, _data: dict[str, Any]) -> None:
        if self._shutdown:
            return
        win = self._task_manager.get_window(hwnd)
        if win is not None and win.is_taskbar_window():
            title = win.title or win.get_title() or "Unknown"
            app_id = win.process_name or "Unknown"
            with self._lock:
                self._windows_mirror[hwnd] = (title, app_id)
                self._mirror_ready = True
        else:
            with self._lock:
                self._windows_mirror.pop(hwnd, None)

    def _on_tm_window_removed(self, hwnd: int, _data: dict[str, Any]) -> None:
        if self._shutdown:
            return
        with self._lock:
            self._windows_mirror.pop(hwnd, None)

    def _refresh_mirror_on_gui_thread(self, *, rescan: bool, emit_refresh: bool) -> None:
        """Scan TaskbarWindowManager and evaluate COM-backed is_taskbar_window() strictly on the GUI thread."""
        if self._shutdown:
            return
        if rescan and not self._task_manager.is_initialized():
            self._task_manager.rescan_windows()
        windows = list(self._task_manager.get_windows().values())
        mirror: dict[int, tuple[str, str]] = {}
        for win in windows:
            if win.is_taskbar_window():
                title = win.title or win.get_title() or "Unknown"
                app_id = win.process_name or "Unknown"
                mirror[win.hwnd] = (title, app_id)
        now = time.monotonic()
        with self._lock:
            self._windows_mirror = mirror
            self._mirror_ready = True
            self._last_enum_time = now
            self._rescan_pending = False
            refresh_cb = None if (self._shutdown or not emit_refresh) else self.request_refresh
        if refresh_cb:
            try:
                refresh_cb()
            except Exception:
                pass

    def _on_gui_refresh(self) -> None:
        if self._shutdown:
            return
        self._refresh_mirror_on_gui_thread(rescan=not self._task_manager.is_initialized(), emit_refresh=True)

    def on_deactivate(self) -> None:
        with self._lock:
            self._last_enum_time = None

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown = True
            self._rescan_pending = False
            bridge = self._bridge
            self._bridge = None
        for sig, slot in self._tm_connections:
            try:
                sig.disconnect(slot)
            except Exception:
                pass
        self._tm_connections.clear()
        if bridge is not None:
            try:
                bridge.refresh_requested.disconnect(self._on_gui_refresh)
            except Exception:
                pass
            bridge.deleteLater()
        super().shutdown()

    def match(self, text: str) -> bool:
        if self.prefix:
            return text.strip().startswith(self.prefix)
        return True

    def get_results(self, text: str, **kwargs: Any) -> list[ProviderResult]:
        cancel_event = kwargs.get("cancel_event")
        if cancel_event and cancel_event.is_set():
            return []

        now = time.monotonic()
        is_init = self._task_manager.is_initialized()

        if self._on_gui_thread():
            with self._lock:
                stale = self._last_enum_time is None or (now - self._last_enum_time > 1.0)
                needs_rescan = (not is_init) and stale
                needs_snapshot = needs_rescan or (not self._mirror_ready) or (not is_init)
            if needs_snapshot:
                self._refresh_mirror_on_gui_thread(rescan=needs_rescan, emit_refresh=False)
            with self._lock:
                snapshot = list(self._windows_mirror.items())
        else:
            emit_refresh = False
            bridge: _WindowBridge | None = None
            with self._lock:
                if self._shutdown:
                    return []
                mirror_ready = self._mirror_ready
                stale = self._last_enum_time is None or (now - self._last_enum_time > 1.0)
                needs_gui = (not mirror_ready) or (not is_init and stale)
                bridge = self._bridge
                if needs_gui and not self._rescan_pending and bridge is not None:
                    self._rescan_pending = True
                    emit_refresh = True
                snapshot = list(self._windows_mirror.items())
            if emit_refresh and bridge is not None:
                try:
                    bridge.refresh_requested.emit()
                except RuntimeError:
                    pass
            if not mirror_ready:
                return [
                    ProviderResult(
                        title="Loading windows...",
                        description="Scanning open windows",
                        icon_path=ICON_WINDOWS_SWITCHER,
                        provider=self.name,
                        is_loading=True,
                    )
                ]

        if cancel_event and cancel_event.is_set():
            return []

        query_text = self.get_query_text(text) if self.prefix and text.startswith(self.prefix) else text
        query_lower = query_text.strip().lower()

        z_order = enum_windows()
        if cancel_event and cancel_event.is_set():
            return []

        z_order_map = {hwnd: i for i, hwnd in enumerate(z_order)}

        results_data: list[tuple[float, int, int, str, str]] = []
        for hwnd, (title, app_id) in snapshot:
            if cancel_event and cancel_event.is_set():
                return []

            if query_lower:
                score_title = fuzzy_score(query_lower, title)
                score_app = fuzzy_score(query_lower, app_id)

                fs = None
                if score_title is not None and score_app is not None:
                    fs = max(score_title, score_app)
                elif score_title is not None:
                    fs = score_title
                elif score_app is not None:
                    fs = score_app

                if fs is None:
                    continue  # Filter out
            else:
                fs = 0.0

            results_data.append((fs, z_order_map.get(hwnd, 99999), hwnd, title, app_id))

        # Sort match score (descending), then Z-order (ascending)
        results_data.sort(key=lambda x: (-x[0], x[1]))

        # Format output
        results: list[ProviderResult] = []
        for _, _, hwnd, title, app_id in results_data[: self.max_results]:
            results.append(
                ProviderResult(
                    title=title,
                    description=f"Running - {os.path.splitext(app_id)[0]}",
                    icon_source=WindowIcon(hwnd),
                    provider=self.name,
                    id=f"win_{hwnd}",
                    action_data={"hwnd": hwnd},
                )
            )

        return results

    def execute(self, result: ProviderResult) -> bool:
        hwnd = result.action_data.get("hwnd")
        if hwnd:
            if not IsWindow(hwnd):
                return False

            try:

                def _do_focus():
                    try:
                        base, focus_target = resolve_base_and_focus(hwnd)
                        if IsIconic(base):
                            restore_window(base)
                        else:
                            show_window(base)

                        set_foreground(focus_target or base)
                    except Exception:
                        try:
                            if IsIconic(hwnd):
                                restore_window(hwnd)
                            else:
                                show_window(hwnd)
                        except Exception as final_e:
                            logging.error("Failed to show window %s: %s", hwnd, final_e)

                # Defer the actual focus call so the Quick Launch widget has time to hide
                QTimer.singleShot(0, _do_focus)
                return True
            except Exception as e:
                logging.error("Failed to set up delayed window focus %s: %s", hwnd, e)
        return False
