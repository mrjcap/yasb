"""Start's apps, read once for every widget that shows apps and read again whenever apps change."""

import logging
from contextlib import suppress
from typing import ClassVar

from PyQt6.QtCore import QCoreApplication, QObject, QThread, pyqtSignal

from core.services.apps import reader as apps_reader
from core.services.apps.reader import ControlPanelItem, Shortcut, StartApp, read_start_apps
from core.services.apps.watcher import AppChanges


def _read_snapshot() -> tuple[list[StartApp] | None, list[Shortcut], list[ControlPanelItem]]:
    if read_start_apps is not apps_reader.read_start_apps:
        return read_start_apps()
    apps: list[StartApp] | None
    try:
        apps = apps_reader._read_all_apps()  # pyright: ignore[reportPrivateUsage]
    except Exception:
        logging.exception("Could not read All apps")
        apps = None
    shortcuts = apps_reader._or_empty(  # pyright: ignore[reportPrivateUsage]
        apps_reader._read_shortcuts,  # pyright: ignore[reportPrivateUsage]
        "the Start menu shortcuts",
    )
    control_panel = apps_reader._or_empty(  # pyright: ignore[reportPrivateUsage]
        apps_reader._read_control_panel,  # pyright: ignore[reportPrivateUsage]
        "the Control Panel items",
    )
    return apps, shortcuts, control_panel


class _Reader(QThread):
    read = pyqtSignal(object)

    def run(self) -> None:
        self.read.emit(_read_snapshot())


class StartApps(QObject):
    """What Start lists, as last read: apps (All apps, A to Z), shortcuts (the Start menus' shortcut files) and
    control_panel (its items). Each widget picks what it shows; changed comes after a read that found a change."""

    changed = pyqtSignal()

    _instance: ClassVar[StartApps | None] = None

    @classmethod
    def instance(cls) -> StartApps:
        """The one StartApps, read on first use and stopped as YASB quits."""
        if cls._instance is None:
            cls._instance = cls()
            app = QCoreApplication.instance()
            if app is not None:
                app.aboutToQuit.connect(cls._instance.stop)
        return cls._instance

    def __init__(self) -> None:
        super().__init__()
        self.apps: list[StartApp] = []
        self.shortcuts: list[Shortcut] = []
        self.control_panel: list[ControlPanelItem] = []
        self.loaded = False
        self._reader: _Reader | None = None
        self._read_again = False
        self._stopped = False
        self._changes = AppChanges(self)
        self._changes.changed.connect(self._on_apps_changed)
        self._read()

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._read_again = False
        with suppress(TypeError, RuntimeError):
            self._changes.changed.disconnect(self._on_apps_changed)
        self._changes.stop()
        reader, self._reader = self._reader, None
        if reader is not None:
            with suppress(TypeError, RuntimeError):
                reader.read.disconnect(self._store)
            with suppress(TypeError, RuntimeError):
                reader.finished.disconnect(self._finished)
            reader.wait()
            reader.deleteLater()

    def _on_apps_changed(self) -> None:
        if self._stopped:
            return
        logging.info("Apps were installed, removed or updated, rebuild.")
        self._read()

    def _read(self) -> None:
        if self._stopped:
            return
        if self._reader is not None:
            self._read_again = True
            return
        reader = _Reader()
        reader.read.connect(self._store)
        reader.finished.connect(self._finished)
        self._reader = reader
        reader.start()

    def _store(self, read: tuple[list[StartApp] | None, list[Shortcut], list[ControlPanelItem]]) -> None:
        if self._stopped:
            return
        apps, shortcuts, control_panel = read
        if apps is None:
            if not self.loaded:
                return
            apps = self.apps
        elif not apps and self.loaded and self.apps:
            logging.warning("Ignoring transient empty Start apps read; preserving %d existing apps.", len(self.apps))
            apps = self.apps
        if self.loaded and (apps, shortcuts, control_panel) == (self.apps, self.shortcuts, self.control_panel):
            return
        self.apps, self.shortcuts, self.control_panel = apps, shortcuts, control_panel
        self.loaded = True
        self.changed.emit()

    def _finished(self) -> None:
        reader, self._reader = self._reader, None
        if reader is not None:
            reader.deleteLater()
        if self._stopped:
            self._read_again = False
            return
        if self._read_again:
            self._read_again = False
            self._read()
