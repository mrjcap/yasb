# pyright: reportPrivateUsage=false

"""Formal-verification regression tests for audio-loopback-and-wasapi."""

from __future__ import annotations

import math
import threading
from types import SimpleNamespace
from typing import Any

import pytest
from pycaw.constants import DEVICE_STATE
from pycaw.pycaw import EDataFlow, ERole
from PyQt6.QtGui import QGuiApplication

from core.services.audio_visualizer.loopback import AudioVisualizerCaptureService
from core.services.audio_visualizer.spectrum import FFT_SIZE
from core.services.microphone import service as mic_mod
from core.services.volume import service as vol_mod

# ---------------------------------------------------------------------------
# AUD-WASAPI-001: attach() / _ensure_thread() racing shutdown()
# ---------------------------------------------------------------------------


def test_aud_wasapi_001_attach_aborts_when_shutdown_races_register_watcher(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = AudioVisualizerCaptureService(source="test-fv-001-race")
    watcher_ops: list[str] = []
    started_threads: list[str] = []
    real_start = threading.Thread.start

    def tracking_start(self: threading.Thread) -> None:
        started_threads.append(self.name)
        real_start(self)

    def reg_then_shutdown() -> None:
        watcher_ops.append("register")
        # Simulate shutdown() completing while attach() is outside _lock in _register_device_watcher().
        svc.shutdown()

    def unreg() -> None:
        watcher_ops.append("unregister")

    monkeypatch.setattr(threading.Thread, "start", tracking_start)
    monkeypatch.setattr(svc, "_register_device_watcher", reg_then_shutdown)
    monkeypatch.setattr(svc, "_unregister_device_watcher", unreg)

    attached = svc.attach(60, frozenset({"average"}))

    assert attached is False
    assert svc._running is False
    assert svc._thread is None
    assert svc._readers == []
    assert svc._active_readers == 0
    assert (svc._audio_event, svc._wake_event, svc._stop_event) == (0, 0, 0)
    assert started_threads == []
    assert watcher_ops == ["register", "unregister", "unregister"]


def test_aud_wasapi_001_attach_rejected_while_shutdown_waiters_active(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = AudioVisualizerCaptureService(source="test-fv-001-waiters")
    watcher_called = False

    def spy_register() -> None:
        nonlocal watcher_called
        watcher_called = True

    monkeypatch.setattr(svc, "_register_device_watcher", spy_register)
    try:
        with svc._lock:
            svc._shutdown_waiters = 1
        assert svc.attach(60, frozenset({"average"})) is False
        assert svc._ensure_thread() is False
        assert watcher_called is False
        assert svc._readers == []
        assert svc._running is False
    finally:
        with svc._lock:
            svc._shutdown_waiters = 0
        svc.shutdown()


# ---------------------------------------------------------------------------
# AUD-WASAPI-002: _publish_frame() / _publish_silence() after shutdown()
# ---------------------------------------------------------------------------


def test_aud_wasapi_002_publish_frame_and_silence_noop_when_not_running(
    qapp: QGuiApplication,
) -> None:
    svc = AudioVisualizerCaptureService(source="test-fv-002-publish")
    started_events: list[bool] = []
    frame_events: list[bool] = []
    svc.audio_started.connect(lambda: started_events.append(True))
    svc.frame_ready.connect(lambda: frame_events.append(True))

    samples = [0.5 * math.sin(i * 0.1) for i in range(FFT_SIZE)]
    try:
        with svc._lock:
            svc._running = False
            svc._active = False
            svc._readers = [(60, frozenset({"average"}))]
            svc._active_readers = 1
            svc._wanted_channels = frozenset({"average"})
            svc._frame_pending = False
            svc._last_emit_ns = 0
            svc._ring_l.clear()
            svc._ring_l.extend(samples)
            svc._ring_r.clear()
            svc._ring_r.extend(samples)

        svc._publish_frame()
        assert svc._active is False
        assert svc._channel_mags == {}
        assert started_events == []
        assert frame_events == []

        with svc._lock:
            svc._active = True
            svc._frame_pending = False
            svc._last_emit_ns = 0
        svc._publish_silence()
        assert frame_events == []
    finally:
        svc.shutdown()


# ---------------------------------------------------------------------------
# AUD-WASAPI-003: _SharedDeviceCallback locks state and releases before emit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["volume", "microphone"])
def test_aud_wasapi_003_device_callback_releases_state_lock_before_emit_and_tracks_replug(
    kind: str,
) -> None:
    if kind == "volume":
        flow = EDataFlow.eRender.value
        cb_cls: type[Any] = vol_mod._SharedDeviceCallback
    else:
        flow = EDataFlow.eCapture.value
        cb_cls = mic_mod._SharedDeviceCallback

    emitted: list[bool] = []
    cb_holder: list[Any] = []

    class _FakeSignal:
        def emit(self) -> None:
            assert not cb_holder[0]._state_lock.locked(), "_state_lock must not be held during emit()"
            emitted.append(True)

    fake_service = SimpleNamespace(device_change_requested=_FakeSignal())
    cb = cb_cls(fake_service)
    cb_holder.append(cb)

    # Normal default -> remove -> replug sequence emits all 3 notifications.
    cb.on_default_device_changed("flow", flow, "eMultimedia", ERole.eMultimedia.value, "d1")
    cb.on_device_removed("d1")
    cb.on_default_device_changed("flow", flow, "eMultimedia", ERole.eMultimedia.value, "d1")
    assert len(emitted) == 3

    # Also verify state change to UNPLUGGED clears _last_device_id cleanly under lock.
    cb.on_device_state_changed("d1", "Unplugged", DEVICE_STATE.UNPLUGGED.value)
    cb.on_default_device_changed("flow", flow, "eMultimedia", ERole.eMultimedia.value, "d1")
    assert len(emitted) == 5

    # Verify concurrent default-change + removal never corrupts _state_lock or raises.
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def default_worker() -> None:
        try:
            for i in range(100):
                barrier.wait()
                cb.on_default_device_changed("flow", flow, "eMultimedia", ERole.eMultimedia.value, f"dev-{i}")
        except BaseException as exc:
            errors.append(exc)

    def remove_worker() -> None:
        try:
            for i in range(100):
                barrier.wait()
                cb.on_device_removed(f"dev-{i}")
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=default_worker)
    t2 = threading.Thread(target=remove_worker)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert errors == []
    assert not cb._state_lock.locked()
