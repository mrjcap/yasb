import contextlib
import logging
import signal
import socket
import traceback
from collections.abc import Generator
from types import FrameType

from PyQt6 import sip
from PyQt6.QtCore import QEventLoop, QSocketNotifier, Qt, QTimer, pyqtSlot
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtQml import QQmlEngine

from core.app.addon_updates import AddonUpdateChecker
from core.app.controller import exit_application, mark_shutting_down, stop_cli_server
from core.app.tray import SystemTrayManager
from core.app.update.service import get_update_service, start_update_checker
from core.app.watcher import ConfigWatcher
from core.app.windows.alert_dialog import close_alerts, show_alert
from core.app.windows.qml_window import close_windows
from core.bar.graphics_memory import GraphicsMemory
from core.bar.manager import BarManager
from core.config import ConfigError, load_config
from core.events.service import EventService
from core.qml_types import register_qml_types
from core.services.media.art import MEDIA_ART_PROVIDER, MediaArtProvider
from core.services.systray.systray import SYSTRAY_ICON_PROVIDER, SystrayIconProvider
from core.utils.icons.image_provider import ICON_PROVIDER, IconImageProvider
from core.utils.win32.composition import shutdown_composition
from core.utils.win32.fonts import start_font_loader
from core.validation.config import YasbConfig
from settings import QML_IMPORT_PATH

# Lazy: a normal start never needs the setup
lazy from core.app.windows.setup import Setup
lazy from core.setup import setup_reason


class YASBApplication(QGuiApplication):
    """Owns the QML engine, the bars, the tray and the file watcher, and runs them until YASB exits."""

    _about_to_quit_emitted: bool = False
    _graphics_memory: GraphicsMemory | None = None

    def __init__(self, args: list[str]):
        super().__init__(args)
        # Alerts and popups are windows too, and closing the last one must not end YASB
        self.setQuitOnLastWindowClosed(False)
        register_qml_types()
        self._engine = QQmlEngine()
        self._engine.addImportPath(QML_IMPORT_PATH)
        self._engine.addImageProvider(ICON_PROVIDER, IconImageProvider())
        self._engine.addImageProvider(MEDIA_ART_PROVIDER, MediaArtProvider())
        self._engine.addImageProvider(SYSTRAY_ICON_PROVIDER, SystrayIconProvider())
        start_font_loader()
        self._bars: BarManager | None = None
        self._tray: SystemTrayManager | None = None
        self._setup: Setup | None = None
        self._watcher: ConfigWatcher | None = None
        self._addon_updates: AddonUpdateChecker | None = None
        self._about_to_quit_emitted = False
        self.aboutToQuit.connect(self._mark_about_to_quit_emitted)
        self.aboutToQuit.connect(mark_shutting_down)
        self.aboutToQuit.connect(self._stop_watching)
        self._graphics_memory = GraphicsMemory(self)
        self.aboutToQuit.connect(self._graphics_memory.stop)

    def _mark_about_to_quit_emitted(self) -> None:
        self._about_to_quit_emitted = True

    @pyqtSlot()
    @pyqtSlot(int)
    def exit(self, returnCode: int = 0) -> None:  # pyright: ignore[reportIncompatibleMethodOverride]
        tray = getattr(self, "_tray", None)
        if tray is not None and hasattr(tray, "dismiss_menu"):
            tray.dismiss_menu()
        super().exit(returnCode)

    @pyqtSlot()
    def quit(self) -> None:  # pyright: ignore[reportIncompatibleMethodOverride]
        tray = getattr(self, "_tray", None)
        if tray is not None and hasattr(tray, "dismiss_menu"):
            tray.dismiss_menu()
        super().quit()

    def run(self) -> int:
        try:
            with _exit_on_ctrl_c():
                return self.exec() if self._start() else 1
        finally:
            mark_shutting_down()
            stop_cli_server()
            try:
                EventService().shutdown()
            except Exception:
                logging.exception("Failed to shut down event service during cleanup")
            if not self._about_to_quit_emitted:
                self._about_to_quit_emitted = True
                try:
                    self.aboutToQuit.emit()
                except Exception:
                    logging.exception("Failed to emit aboutToQuit during cleanup")
            self._cleanup_subsystems()
            # Qt's threads still call or delete Python objects while the engine goes, which hangs for good once
            # Python itself is shutting down. All bars and windows are closed above before the engine is deleted.
            sip.delete(self._engine)
            shutdown_composition()

    def _start(self) -> bool:
        try:
            config = load_config()
        except ConfigError as e:
            if self._show_setup():
                return True
            _report_startup_error("YASB could not start", str(e), e.details)
            return False
        except Exception as e:
            _report_startup_error("YASB stopped while starting", str(e) or type(e).__name__, traceback.format_exc())
            return False
        return self._start_bars(config)

    def _start_bars(self, config: YasbConfig) -> bool:
        try:
            self._bars = BarManager(config, self._engine)
            self._bars.initialize_bars()
            self._watcher = ConfigWatcher(self._bars)
            self._tray = SystemTrayManager(self._bars)
            self._tray.show()
            self._addon_updates = AddonUpdateChecker(self)
            if config.update_check:
                _start_update_checker()
        except Exception as e:
            self._cleanup_subsystems()
            _report_startup_error("YASB stopped while starting", str(e) or type(e).__name__, traceback.format_exc())
            return False
        return True

    def _show_setup(self) -> bool:
        """Opens the setup if config.yaml needs it; False if it did not."""
        reason = setup_reason()
        if reason is None:
            return False
        setup = Setup(reason)
        # Queued, so the bars start after the window closes
        setup.finished.connect(self._finish_setup, Qt.ConnectionType.QueuedConnection)
        if not setup.show(self._engine):
            setup.deleteLater()
            return False
        # The window deletes it on closing
        self._setup = setup
        return True

    def _finish_setup(self) -> None:
        self._setup = None
        try:
            config = load_config()
        except ConfigError as e:
            _report_startup_error("YASB could not start", str(e), e.details)
            self.exit(1)
            return
        except Exception as e:
            _report_startup_error("YASB stopped while starting", str(e) or type(e).__name__, traceback.format_exc())
            self.exit(1)
            return
        if not self._start_bars(config):
            self.exit(1)

    def _cleanup_subsystems(self) -> None:
        self._stop_watching()
        if self._graphics_memory is not None:
            try:
                self._graphics_memory.stop()
            except Exception:
                logging.exception("Failed to stop graphics memory watcher during cleanup")
        if self._tray is not None:
            tray = self._tray
            self._tray = None
            try:
                tray.close()
            except Exception:
                logging.exception("Failed to close system tray during cleanup")
        if self._bars is not None:
            bars = self._bars
            self._bars = None
            try:
                bars.shutdown()
            except Exception:
                logging.exception("Failed to shut down bar manager during cleanup")
        self._setup = None
        if self._addon_updates is not None:
            addon_updates = self._addon_updates
            self._addon_updates = None
            try:
                if not sip.isdeleted(addon_updates):
                    timer = getattr(addon_updates, "_timer", None)
                    if isinstance(timer, QTimer) and not sip.isdeleted(timer):
                        timer.stop()
                    sip.delete(addon_updates)
            except Exception:
                logging.exception("Failed to stop addon update checker during cleanup")
        try:
            close_windows()
        except Exception:
            logging.exception("Failed to close windows during cleanup")
        try:
            close_alerts()
        except Exception:
            logging.exception("Failed to close alerts during cleanup")

    def _stop_watching(self) -> None:
        if self._watcher is not None:
            watcher = self._watcher
            self._watcher = None
            try:
                watcher.stop()
            except Exception:
                logging.exception("Failed to stop config watcher")


@contextlib.contextmanager
def _exit_on_ctrl_c() -> Generator[None]:
    def handle_ctrl_c(_signum: int, _frame: FrameType | None) -> None:
        exit_application("Exiting Application from Ctrl+C...")

    previous = signal.signal(signal.SIGINT, handle_ctrl_c)
    # Python runs a signal handler only once Python code runs again, and an idle exec() runs none, so the
    # signal also writes to a socket that wakes Qt
    receiver: socket.socket | None = None
    sender: socket.socket | None = None
    notifier: QSocketNotifier | None = None
    wakeup_installed = False

    def drain(*_: object) -> None:
        if receiver is None:
            return
        try:
            receiver.recv(64)
        except BlockingIOError, OSError:
            pass

    try:
        receiver, sender = socket.socketpair()
        receiver.setblocking(False)
        sender.setblocking(False)
        notifier = QSocketNotifier(sip.voidptr(receiver.fileno()), QSocketNotifier.Type.Read)
        notifier.activated.connect(drain)
        signal.set_wakeup_fd(sender.fileno())
        wakeup_installed = True
        yield
    finally:
        if wakeup_installed:
            with contextlib.suppress(ValueError, OSError):
                signal.set_wakeup_fd(-1)
        signal.signal(signal.SIGINT, previous)
        if notifier is not None and not sip.isdeleted(notifier):
            notifier.setEnabled(False)
            sip.delete(notifier)
        if receiver is not None:
            receiver.close()
        if sender is not None:
            sender.close()


def _report_startup_error(title: str, message: str, details: str) -> None:
    logging.error("%s: %s\n%s", title, message, details)
    closed = QEventLoop()
    done = False

    def finish() -> None:
        nonlocal done
        done = True
        closed.quit()

    show_alert(title, message, details, finish)
    if not done:
        closed.exec()
    close_alerts()


def _start_update_checker() -> None:
    try:
        if get_update_service().is_update_supported():
            start_update_checker()
    except Exception as e:
        logging.error("Failed to start auto update service: %s", e)
