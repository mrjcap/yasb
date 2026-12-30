import logging
from typing import TYPE_CHECKING, override

from PyQt6 import sip
from PyQt6.QtCore import QEvent, QObject, QPoint, QRect, Qt, QTimer
from PyQt6.QtGui import QCursor, QGuiApplication, QWindow
from PyQt6.QtQuick import QQuickItem

if TYPE_CHECKING:
    from core.bar.window import BarWindow

HIDE_DELAY_MS = 600


class AutoHideZone(QWindow):
    def __init__(self, bar: BarWindow):
        super().__init__()
        self._bar = bar
        self.setFlags(
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.NoDropShadowWindowHint
        )
        # A layered window passes clicks through where it is fully transparent, so the zone keeps a trace of alpha
        self.setOpacity(0.01)

    @override
    def event(self, a0: QEvent | None) -> bool:
        if a0 is not None and a0.type() == QEvent.Type.Enter and self._bar.autohide_manager is not None:
            self._bar.autohide_manager.show_bar()
        return super().event(a0)


def _find_parent_window(popup: QWindow) -> QWindow | None:
    """The window of the item a popup was made in, since popups have no transient parent."""
    item = QObject.parent(popup)
    while item is not None and not isinstance(item, QQuickItem):
        item = item.parent()
    return None if item is None else item.window()


class AutoHideManager(QObject):
    def __init__(self, bar: BarWindow, parent: QObject | None = None):
        super().__init__(parent)
        self.bar = bar
        self._zone: AutoHideZone | None = None
        self._hide_timer: QTimer | None = None
        self._zone_timer: QTimer | None = None
        self._enabled = False

    def setup_autohide(self) -> None:
        self._enabled = True
        self._zone = AutoHideZone(self.bar)
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide_bar)
        self._zone_timer = QTimer(self)
        self._zone_timer.setSingleShot(True)
        self._zone_timer.timeout.connect(self.setup_detection_zone)
        self.bar.installEventFilter(self)

        try:
            self.bar.remove_app_bar()
        except Exception as e:
            logging.error("Failed to remove AppBar reservation: %s", e)

        self._zone_timer.start(HIDE_DELAY_MS)

    def setup_detection_zone(self) -> None:
        if not self._enabled or self._zone is None or sip.isdeleted(self.bar):
            return
        screen = self.bar.screen()
        if screen is None:
            return
        area = screen.geometry()
        edge = self.bar.config.edge
        if edge == "top":
            self._zone.setGeometry(area.x(), area.y(), area.width(), 1)
        elif edge == "bottom":
            self._zone.setGeometry(area.x(), area.y() + area.height() - 1, area.width(), 1)
        elif edge == "left":
            self._zone.setGeometry(area.x(), area.y(), 1, area.height())
        else:
            self._zone.setGeometry(area.x() + area.width() - 1, area.y(), 1, area.height())
        self.restart_hide_timer()

    def restart_hide_timer(self) -> None:
        if self._hide_timer is not None:
            self._hide_timer.start(HIDE_DELAY_MS)

    def hide_zone(self) -> None:
        if self._zone is not None:
            self._zone.hide()

    def show_bar(self) -> None:
        if self._enabled and (not self.bar.isVisible() or self.bar.is_hiding):
            self.hide_zone()
            self.bar.show_bar()

    def hide_bar(self) -> None:
        if not self._enabled or not self.bar.isVisible():
            return
        if self._should_stay_visible():
            self.restart_hide_timer()
            return
        self.bar.hide_bar()
        if self._zone is not None:
            self._zone.show()
            self._zone.raise_()

    def _belongs_to_bar(self, window: QWindow) -> bool:
        seen: set[int] = set()
        current = window
        while id(current) not in seen:
            seen.add(id(current))
            if (
                current.property("ownerBar") is self.bar
                or current.property("_placedOwnerBar") is self.bar
                or current.property("barWindow") is self.bar
            ):
                return True
            parent = current.transientParent() or _find_parent_window(current)
            if parent is self.bar:
                return True
            if parent is None:
                # Fall back to QObject.parent() chain in case a window is parented directly to the bar
                parent_obj = QObject.parent(current)
                while parent_obj is not None:
                    if parent_obj is self.bar:
                        return True
                    if isinstance(parent_obj, QQuickItem) and parent_obj.window() is self.bar:
                        return True
                    parent_obj = QObject.parent(parent_obj)
                return False
            current = parent
        return False

    def _should_stay_visible(self) -> bool:
        cursor = QCursor.pos()
        for window in QGuiApplication.topLevelWindows():
            if window is self.bar or window is self._zone or not window.isVisible():
                continue
            if self._belongs_to_bar(window) or window.geometry().contains(cursor):
                return True
        return False

    @override
    def eventFilter(self, a0: QObject | None, a1: QEvent | None) -> bool:
        if a0 is self.bar and a1 is not None and self._enabled:
            if a1.type() == QEvent.Type.Enter and self._hide_timer is not None:
                self._hide_timer.stop()
            elif a1.type() == QEvent.Type.Leave:
                cursor = QCursor.pos()
                if not self.is_mouse_in_safe_zone(cursor, self.bar.geometry()) or not self._hide_timer_active():
                    self.restart_hide_timer()
        return False

    def _hide_timer_active(self) -> bool:
        return self._hide_timer is not None and self._hide_timer.isActive()

    def is_mouse_in_safe_zone(self, cursor: QPoint, bar: QRect) -> bool:
        """Is the cursor in the gap between the bar and its screen edge?"""
        screen = self.bar.screen()
        if screen is None:
            return False
        area = screen.geometry()
        x = cursor.x() - area.x()
        y = cursor.y() - area.y()
        bar_x = bar.x() - area.x()
        bar_y = bar.y() - area.y()
        edge = self.bar.config.edge
        if self.bar.config.vertical:
            if y < bar_y or y >= bar_y + bar.height():
                return False
            if edge == "left":
                return 0 <= x < bar_x
            return bar_x + bar.width() <= x < area.width()
        if x < bar_x or x >= bar_x + bar.width():
            return False
        if edge == "top":
            return 0 <= y < bar_y
        return bar_y + bar.height() <= y < area.height()

    def is_enabled(self) -> bool:
        return self._enabled

    def cleanup(self, restore_app_bar: bool = True) -> None:
        if self._zone_timer is not None:
            self._zone_timer.stop()
        if self._hide_timer is not None:
            self._hide_timer.stop()
        if self._zone is not None:
            self._zone.hide()
            self._zone.destroy()
            self._zone = None
        if not sip.isdeleted(self.bar):
            self.bar.removeEventFilter(self)
        self._enabled = False

        if restore_app_bar and not sip.isdeleted(self.bar):
            try:
                self.bar.update_app_bar()
            except Exception as e:
                logging.error("Failed to restore AppBar reservation: %s", e)
