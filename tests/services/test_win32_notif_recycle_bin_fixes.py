"""Regression tests for uint32 notification IDs and negative recycle bin shell values."""

from __future__ import annotations

from typing import Any

import pytest
from PyQt6.QtCore import QObject, pyqtSignal

from core.services.notifications.windows_notification import WindowsNotificationEventListener
from core.services.recycle_bin import recycle_bin_monitor as bin_mod


class _IdReceiver(QObject):
    def __init__(self) -> None:
        super().__init__()
        self.received: list[object] = []

    def capture(self, value: object) -> None:
        self.received.append(value)


def test_uint32_toast_id_does_not_overflow() -> None:
    assert isinstance(WindowsNotificationEventListener.remove_notification, pyqtSignal)
    listener = WindowsNotificationEventListener.__new__(WindowsNotificationEventListener)
    QObject.__init__(listener)
    receiver = _IdReceiver()
    listener.remove_notification.connect(receiver.capture)
    large_id = 0x80000001
    listener.remove_notification.emit(large_id)
    assert receiver.received == [large_id]


def test_negative_recycle_bin_values_clamped_to_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeShell32:
        def SHQueryRecycleBinW(self, _root: object, info_ptr: Any) -> int:
            info = info_ptr._obj  # pyright: ignore[reportPrivateUsage]
            info.i64Size = -512
            info.i64NumItems = -3
            return bin_mod.S_OK

    monkeypatch.setattr(bin_mod, "shell32", _FakeShell32())
    info = bin_mod._query_bin_info()  # pyright: ignore[reportPrivateUsage]
    assert info == {"size_bytes": 0, "num_items": 0}
