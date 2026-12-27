import logging
from contextlib import suppress

from PyQt6 import sip
from PyQt6.QtCore import QMetaObject, QObject, QRectF, pyqtProperty, pyqtSignal
from PyQt6.QtQuick import QQuickItem, QQuickWindow

from core.bar.window import BarWindow
from core.utils.win32.composition import BackdropWindow, host_backdrop_supported


class Backdrop(QObject):
    """Blurs behind an item while it shows in a popup window of a bar that has a backdrop."""

    itemChanged = pyqtSignal()
    barChanged = pyqtSignal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._item: QQuickItem | None = None
        self._bar: QQuickWindow | None = None
        self._window: QQuickWindow | None = None
        self._backdrop_window: BackdropWindow | None = None
        self._window_conns: tuple[QMetaObject.Connection, ...] = ()
        self._destroyed_conn: QMetaObject.Connection | None = None
        self._shown: tuple[object, ...] | None = None

    def _get_item(self) -> QQuickItem | None:
        return self._item

    def _set_item(self, item: QQuickItem | None) -> None:
        if item is self._item:
            return
        if self._item is not None and not sip.isdeleted(self._item):
            with suppress(TypeError, RuntimeError):
                self._item.windowChanged.disconnect(self._attach)
        self._item = item
        if item is not None:
            item.windowChanged.connect(self._attach)
        self._attach()
        self.itemChanged.emit()

    item = pyqtProperty(QQuickItem, _get_item, _set_item, notify=itemChanged)

    def _get_bar(self) -> QQuickWindow | None:
        return self._bar

    def _set_bar(self, bar: QQuickWindow | None) -> None:
        if bar is not self._bar:
            self._bar = bar
            self._attach()
            self.barChanged.emit()

    # The bar window whose backdrop setting decides whether the item gets blur
    bar = pyqtProperty(QQuickWindow, _get_bar, _set_bar, notify=barChanged)

    def _detach(self) -> None:
        window, backdrop = self._window, self._backdrop_window
        conns, self._window_conns = self._window_conns, ()
        destroyed_conn, self._destroyed_conn = self._destroyed_conn, None
        self._window = None
        self._backdrop_window = None
        self._shown = None
        if destroyed_conn is not None:
            with suppress(TypeError, RuntimeError):
                QObject.disconnect(destroyed_conn)
        if window is not None and not sip.isdeleted(window):
            for conn in conns:
                with suppress(TypeError, RuntimeError):
                    QObject.disconnect(conn)
        if backdrop is not None and not sip.isdeleted(backdrop):
            backdrop.close()

    def _on_window_destroyed(self, destroyed: object = None) -> None:
        if destroyed is not None and destroyed is not self._window:
            return
        self._detach()

    def _attach(self) -> None:
        item = self._item
        window = item.window() if item is not None and not sip.isdeleted(item) else None
        if window is None:
            self._detach()
            return
        bar = self._bar
        if (
            bar is None
            or sip.isdeleted(bar)
            or not isinstance(bar, BarWindow)
            or not bar.config.backdrop
            or not host_backdrop_supported()
        ):
            self._detach()
            return
        if (
            window is self._window
            and self._backdrop_window is not None
            and not sip.isdeleted(self._backdrop_window)
            and not self._backdrop_window.closed
        ):
            return
        self._detach()
        try:
            backdrop = BackdropWindow(window)
        except OSError, RuntimeError:
            logging.exception("Could not create the backdrop for a popup of bar %s", bar.name)
            return
        conns = (
            window.afterAnimating.connect(self._follow),
            window.visibleChanged.connect(self._visible_changed),
            window.destroyed.connect(self._on_window_destroyed),
        )
        self._window = window
        self._backdrop_window = backdrop
        self._window_conns = conns
        self._shown = None

        def _cleanup_on_destroy() -> None:
            if not sip.isdeleted(window):
                for conn in conns:
                    with suppress(TypeError, RuntimeError):
                        QObject.disconnect(conn)
            if not sip.isdeleted(backdrop):
                backdrop.close()

        self._destroyed_conn = self.destroyed.connect(_cleanup_on_destroy)
        self._follow()

    def _visible_changed(self, visible: bool) -> None:
        if self.sender() is not self._window:
            return
        if not visible and self._backdrop_window is not None and not sip.isdeleted(self._backdrop_window):
            self._backdrop_window.set_opacity(0)
            self._shown = None

    def _follow(self) -> None:
        sender = self.sender()
        if sender is not None and sender is not self._window:
            return
        item, window, backdrop = self._item, self._window, self._backdrop_window
        if (
            item is None
            or window is None
            or backdrop is None
            or sip.isdeleted(item)
            or sip.isdeleted(window)
            or sip.isdeleted(backdrop)
            or backdrop.closed
            or item.window() is not window
        ):
            return
        rect = item.mapRectToScene(QRectF(0, 0, item.width(), item.height()))
        radius = float(item.property("radius") or 0) * (rect.width() / item.width() if item.width() > 0 else 1)
        opacity = item.opacity() if item.isVisible() else 0.0
        parent = item.parentItem()
        while parent is not None:
            opacity *= parent.opacity()
            parent = parent.parentItem()
        area = QRectF(0, 0, window.width(), window.height())
        shown = (area.getRect(), rect.getRect(), radius, opacity)
        if shown != self._shown:
            self._shown = shown
            backdrop.set_shapes(area, [(rect, radius)])
            backdrop.set_opacity(opacity)
