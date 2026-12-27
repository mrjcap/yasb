# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false

from __future__ import annotations

import asyncio
import ctypes
import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from PyQt6.QtGui import QGuiApplication

from core.services.media import media as media_module
from core.services.media.media import MediaService
from core.services.notifications import windows_notification as wn_module
from core.services.notifications.windows_notification import (
    NotificationItem,
    WindowsNotificationEventListener,
)


def _no_thread(_service: MediaService) -> None:
    pass


def _u32_buffer(value: int) -> tuple[ctypes.c_uint32, int]:
    buf = ctypes.c_uint32(value)
    return buf, ctypes.addressof(buf)


class _DummyEvents:
    def __init__(self) -> None:
        self.emitted: list[tuple[str, tuple[Any, ...]]] = []

    def register_event(self, _event: str, _signal: Any) -> None:
        pass

    def unregister_event(self, _event: str, _signal: Any) -> None:
        pass

    def emit_event(self, event: str, *args: Any) -> None:
        self.emitted.append((event, args))


def _make_item(notification_id: int = 42) -> NotificationItem:
    return NotificationItem(
        id=notification_id,
        aumid="Contoso.App",
        app_name="Contoso",
        title="Hello",
        body="Body",
        created_at=datetime(2026, 12, 22, 12, 0, tzinfo=UTC),
        launch="open=1",
    )


# ---- MNR-001: MediaService stop/task-spawn & init-after-stop races ----


def test_mnr001_start_task_rejects_spawn_after_stop_set(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(MediaService, "_run", _no_thread)
    monkeypatch.setattr(MediaService, "_instance", None)
    svc = MediaService.instance()
    try:
        ran = False

        async def work() -> None:
            nonlocal ran
            ran = True

        async def scenario() -> None:
            svc._stop.set()
            svc._start_task(work)
            await asyncio.sleep(0)

        svc._loop.run_until_complete(scenario())
        assert ran is False
        assert svc._tasks == set()
    finally:
        svc._loop.close()


def test_mnr001_watch_aborts_before_subscribing_when_stopped_during_request_async(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(MediaService, "_run", _no_thread)
    monkeypatch.setattr(MediaService, "_instance", None)
    svc = MediaService.instance()
    try:
        subscribed = False
        refreshed = False

        class FakeManager:
            def add_sessions_changed(self, _handler: Any) -> int:
                nonlocal subscribed
                subscribed = True
                return 1

            def add_current_session_changed(self, _handler: Any) -> int:
                nonlocal subscribed
                subscribed = True
                return 2

            def remove_sessions_changed(self, _token: int) -> None:
                pass

            def remove_current_session_changed(self, _token: int) -> None:
                pass

        async def fake_request_async() -> FakeManager:
            svc._stop.set()
            return FakeManager()

        async def fake_refresh(*, follow_system: bool) -> None:
            nonlocal refreshed
            refreshed = follow_system

        monkeypatch.setattr(
            media_module,
            "SessionManager",
            SimpleNamespace(request_async=fake_request_async),
        )
        monkeypatch.setattr(svc, "_refresh", fake_refresh)

        svc._loop.run_until_complete(svc._watch())
        assert subscribed is False
        assert refreshed is False
        assert svc._manager is None
    finally:
        svc._loop.close()


# ---- MNR-002: WindowsNotificationEventListener post-stop _submit/_activate/_refresh/WNF races ----


def test_mnr002_submit_rejects_after_stop_while_loop_still_running(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = _DummyEvents()
    monkeypatch.setattr(wn_module, "EventService", lambda: events)
    listener = WindowsNotificationEventListener()
    loop = asyncio.new_event_loop()
    ready = threading.Event()
    release = threading.Event()
    coro_created = False

    async def hold_loop() -> None:
        ready.set()
        while not release.is_set():
            await asyncio.sleep(0.005)

    def run_loop() -> None:
        asyncio.set_event_loop(loop)
        listener._loop = loop
        listener._async_stop_event = asyncio.Event()
        loop.run_until_complete(hold_loop())
        loop.close()

    t = threading.Thread(target=run_loop, daemon=True)
    t.start()
    try:
        assert ready.wait(timeout=2.0)

        async def dummy() -> None:
            nonlocal coro_created
            coro_created = True

        listener.stop()
        assert listener._submit(dummy) is False
        assert coro_created is False
    finally:
        release.set()
        t.join(timeout=2.0)


def test_mnr002_submit_closes_coroutine_on_runtime_error(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = _DummyEvents()
    monkeypatch.setattr(wn_module, "EventService", lambda: events)
    listener = WindowsNotificationEventListener()
    closed = False

    class FakeCoro:
        def close(self) -> None:
            nonlocal closed
            closed = True

    def factory() -> Any:
        return FakeCoro()

    def raise_runtime_error(_coro: Any, _loop: Any) -> Any:
        raise RuntimeError("Event loop is closed")

    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", raise_runtime_error)
    listener._loop = cast(asyncio.AbstractEventLoop, SimpleNamespace(is_running=lambda: True))
    listener._stopped = False

    assert listener._submit(factory) is False
    assert closed is True


def test_mnr002_activate_aborts_when_stopped(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    events = _DummyEvents()
    monkeypatch.setattr(wn_module, "EventService", lambda: events)
    listener = WindowsNotificationEventListener()
    called: list[str] = []

    monkeypatch.setattr(wn_module, "activate_toast", lambda *_args: called.append("activate") or True)
    monkeypatch.setattr(wn_module, "show_app", lambda *_args: called.append("show") or True)

    async def fake_remove(_notification_id: int) -> None:
        called.append("remove")

    monkeypatch.setattr(listener, "_remove", fake_remove)
    listener._stopped = True

    asyncio.run(listener._activate(_make_item()))
    assert called == []


def test_mnr002_activate_skips_remove_if_stopped_during_toast_call(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = _DummyEvents()
    monkeypatch.setattr(wn_module, "EventService", lambda: events)
    listener = WindowsNotificationEventListener()
    removed = False

    def activate_and_stop(*_args: Any) -> bool:
        listener._stopped = True
        return True

    async def fake_remove(_notification_id: int) -> None:
        nonlocal removed
        removed = True

    monkeypatch.setattr(wn_module, "activate_toast", activate_and_stop)
    monkeypatch.setattr(listener, "_remove", fake_remove)

    asyncio.run(listener._activate(_make_item()))
    assert removed is False


def test_mnr002_wnf_callback_and_refresh_noop_after_stop(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = _DummyEvents()
    monkeypatch.setattr(wn_module, "EventService", lambda: events)
    listener = WindowsNotificationEventListener()
    refresh_called = False

    def fake_schedule_refresh() -> None:
        nonlocal refresh_called
        refresh_called = True

    monkeypatch.setattr(listener, "_schedule_refresh", fake_schedule_refresh)
    listener._stopped = True
    _buf, ptr = _u32_buffer(5)

    assert listener._wnf_toast_callback(0, 1, None, None, ptr, 4) == 0
    assert refresh_called is False
    assert listener.total_notifications == 0
    assert events.emitted == []

    # _refresh() also aborts before reading/emitting when stopped
    read_called = False

    async def fake_read() -> list[NotificationItem]:
        nonlocal read_called
        read_called = True
        return []

    monkeypatch.setattr(wn_module, "REFRESH_DELAY", 0)
    monkeypatch.setattr(listener, "_read_notifications", fake_read)
    listener._refresh_pending = True
    asyncio.run(listener._refresh())
    assert listener._refresh_pending is False
    assert read_called is False
    assert events.emitted == []
