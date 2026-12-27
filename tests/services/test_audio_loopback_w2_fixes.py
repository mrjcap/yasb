# pyright: reportPrivateUsage=false

import logging
import math
import threading
from ctypes import COMError
from typing import Any

import pytest
from pycaw.constants import DEVICE_STATE
from pycaw.pycaw import EDataFlow, ERole
from PyQt6 import sip
from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtGui import QGuiApplication

from core.services.audio_visualizer import levels as levels_module
from core.services.audio_visualizer import loopback as loopback_module
from core.services.audio_visualizer.levels import AudioLevels
from core.services.audio_visualizer.loopback import (
    AudioVisualizerCaptureService,
    _RenderDeviceWatcher,
    normalize_channel,
)
from core.services.audio_visualizer.spectrum import FFT_SIZE, SpectrumSource
from tests.support.qt import wait

TONE = SpectrumSource().magnitudes([0.6 * math.sin(i * 0.05) + 0.3 * math.sin(i * 0.9) for i in range(FFT_SIZE)])


def _co_init_ok(*_args: Any) -> int:
    return 0


def _co_uninit_noop() -> None:
    pass


class _FakeEnumerator:
    def __init__(self, events: list[str] | None = None) -> None:
        self.events = events if events is not None else []
        self.registered: list[Any] = []
        self.unregistered: list[Any] = []

    def RegisterEndpointNotificationCallback(self, watcher: Any) -> None:
        self.registered.append(watcher)
        self.events.append("register_watcher")

    def UnregisterEndpointNotificationCallback(self, watcher: Any) -> None:
        self.unregistered.append(watcher)
        self.events.append("unregister_watcher")


# ---------------------------------------------------------------------------
# AUD-01: NoUseAfterClose — SetEvent under _lock, unregister before close
# ---------------------------------------------------------------------------


def test_aud01_shutdown_signals_stop_under_lock_and_unregisters_before_close(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    timeline: list[str] = []
    closed_handles: set[int] = set()
    uac_handles: list[int] = []
    set_unlocked: list[int] = []
    worker_entered = threading.Event()

    real_set = loopback_module.SetEvent
    real_close = loopback_module.CloseHandle

    svc = AudioVisualizerCaptureService(source="test-aud01-shutdown")
    enum = _FakeEnumerator(timeline)

    def tracking_set(handle: int) -> Any:
        if handle in closed_handles:
            uac_handles.append(handle)
        if not svc._lock.locked():
            set_unlocked.append(handle)
        if handle == svc._stop_event:
            timeline.append("set_stop")
        return real_set(handle)

    def tracking_close(handle: int) -> Any:
        assert handle not in closed_handles, f"double CloseHandle on {handle}"
        closed_handles.add(handle)
        timeline.append("close_handle")
        return real_close(handle)

    def fake_capture_loop() -> None:
        worker_entered.set()
        # Spin on _running so worker exits immediately when shutdown flips _running=False
        while svc._running:
            time_wait = threading.Event()
            time_wait.wait(0.001)

    monkeypatch.setattr(loopback_module, "SetEvent", tracking_set)
    monkeypatch.setattr(loopback_module, "CloseHandle", tracking_close)
    monkeypatch.setattr(loopback_module.AudioUtilities, "GetDeviceEnumerator", lambda: enum)
    monkeypatch.setattr(loopback_module.ole32, "CoInitializeEx", _co_init_ok)
    monkeypatch.setattr(loopback_module.ole32, "CoUninitialize", _co_uninit_noop)
    monkeypatch.setattr(svc, "_capture_loop", fake_capture_loop)

    svc.attach(60, frozenset({"average"}))
    assert worker_entered.wait(timeout=2.0)

    svc.shutdown()

    assert uac_handles == []
    assert set_unlocked == []
    assert len(closed_handles) == 3
    assert "set_stop" in timeline
    assert "unregister_watcher" in timeline
    first_close_idx = timeline.index("close_handle")
    assert timeline.index("set_stop") < first_close_idx
    assert timeline.index("unregister_watcher") < first_close_idx


def test_aud01_request_reopen_attach_detach_set_wake_inside_lock_no_uac(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed_handles: set[int] = set()
    uac_handles: list[int] = []
    set_unlocked: list[int] = []
    real_set = loopback_module.SetEvent
    real_close = loopback_module.CloseHandle

    svc = AudioVisualizerCaptureService(source="test-aud01-wake")

    def tracking_set(handle: int) -> Any:
        if handle in closed_handles:
            uac_handles.append(handle)
        if not svc._lock.locked():
            set_unlocked.append(handle)
        return real_set(handle)

    def tracking_close(handle: int) -> Any:
        assert handle not in closed_handles, f"double CloseHandle on {handle}"
        closed_handles.add(handle)
        return real_close(handle)

    monkeypatch.setattr(loopback_module, "SetEvent", tracking_set)
    monkeypatch.setattr(loopback_module, "CloseHandle", tracking_close)
    monkeypatch.setattr(svc, "_ensure_thread", lambda: True)

    svc._running = True
    svc.attach(60, frozenset({"left"}))
    svc.request_reopen()
    svc.detach(60, frozenset({"left"}), True)

    # Race request_reopen() on a callback thread against shutdown() closing handles
    stop_cb = threading.Event()
    cb_started = threading.Event()

    def callback_storm() -> None:
        cb_started.set()
        while not stop_cb.is_set():
            svc.request_reopen()

    cb_thread = threading.Thread(target=callback_storm, daemon=True)
    cb_thread.start()
    assert cb_started.wait(timeout=2.0)
    svc.shutdown()
    stop_cb.set()
    cb_thread.join(timeout=2.0)

    assert uac_handles == []
    assert set_unlocked == []
    assert len(closed_handles) == 3


# ---------------------------------------------------------------------------
# AUD-02: HandlesOpenWhileWorkerLive — keep _thread & handles across timeout
# ---------------------------------------------------------------------------


def test_aud02_second_shutdown_after_join_timeout_preserves_handles_until_worker_exits(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker_blocked = threading.Event()
    release_worker = threading.Event()
    closed_handles: list[int] = []
    real_close = loopback_module.CloseHandle
    real_join = threading.Thread.join

    def tracking_close(handle: int) -> Any:
        closed_handles.append(handle)
        return real_close(handle)

    def fast_timeout_join(self: threading.Thread, timeout: float | None = None) -> None:
        if timeout == 2.0:
            real_join(self, timeout=0.02)
        else:
            real_join(self, timeout=timeout)

    svc = AudioVisualizerCaptureService(source="test-aud02-timeout")
    enum = _FakeEnumerator()
    original_handles = {svc._audio_event, svc._wake_event, svc._stop_event}

    def blocked_capture_loop() -> None:
        worker_blocked.set()
        release_worker.wait(timeout=5.0)

    monkeypatch.setattr(loopback_module, "CloseHandle", tracking_close)
    monkeypatch.setattr(threading.Thread, "join", fast_timeout_join)
    monkeypatch.setattr(loopback_module.AudioUtilities, "GetDeviceEnumerator", lambda: enum)
    monkeypatch.setattr(loopback_module.ole32, "CoInitializeEx", _co_init_ok)
    monkeypatch.setattr(loopback_module.ole32, "CoUninitialize", _co_uninit_noop)
    monkeypatch.setattr(svc, "_capture_loop", blocked_capture_loop)

    svc.attach(60, frozenset({"average"}))
    assert worker_blocked.wait(timeout=2.0)
    worker_thread = svc._thread
    assert worker_thread is not None and worker_thread.is_alive()

    # First shutdown times out while worker is still blocked
    svc.shutdown()
    assert worker_thread.is_alive()
    assert svc._thread is worker_thread
    assert closed_handles == []
    assert (svc._audio_event, svc._wake_event, svc._stop_event) != (0, 0, 0)
    assert len(enum.unregistered) == 1

    # Second idempotent shutdown while worker is STILL blocked must NOT close handles
    svc.shutdown()
    assert worker_thread.is_alive()
    assert svc._thread is worker_thread
    assert closed_handles == []

    # Direct _close_events() while worker is alive must also refuse to close handles
    svc._close_events()
    assert closed_handles == []

    # Unblock worker -> worker exits and closes the original handles exactly once
    release_worker.set()
    real_join(worker_thread, timeout=2.0)
    assert not worker_thread.is_alive()
    assert set(closed_handles) == original_handles
    assert len(closed_handles) == 3

    # Subsequent shutdown clears dead _thread ref and does not double-close
    svc.shutdown()
    assert svc._thread is None
    assert len(closed_handles) == 3


def test_aud02_clean_restart_recreates_fresh_handles_and_protects_live_worker(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = threading.Event()
    release = threading.Event()
    closed_handles: list[int] = []
    real_close = loopback_module.CloseHandle

    def tracking_close(handle: int) -> Any:
        closed_handles.append(handle)
        return real_close(handle)

    svc = AudioVisualizerCaptureService(source="test-aud02-restart")
    enum = _FakeEnumerator()
    first_handles = {svc._audio_event, svc._wake_event, svc._stop_event}

    def loop_once() -> None:
        entered.set()
        release.wait(timeout=5.0)

    monkeypatch.setattr(loopback_module, "CloseHandle", tracking_close)
    monkeypatch.setattr(loopback_module.AudioUtilities, "GetDeviceEnumerator", lambda: enum)
    monkeypatch.setattr(loopback_module.ole32, "CoInitializeEx", _co_init_ok)
    monkeypatch.setattr(loopback_module.ole32, "CoUninitialize", _co_uninit_noop)
    monkeypatch.setattr(svc, "_capture_loop", loop_once)

    svc.attach(60, frozenset({"average"}))
    assert entered.wait(timeout=2.0)
    release.set()
    svc.shutdown()
    assert set(closed_handles) == first_handles
    assert len(closed_handles) == 3

    # Re-attach after clean exit allocates fresh handles and refuses premature _close_events()
    entered.clear()
    release.clear()
    svc.attach(60, frozenset({"average"}))
    assert entered.wait(timeout=2.0)
    second_handles = {svc._audio_event, svc._wake_event, svc._stop_event}
    assert all(second_handles)
    svc._close_events()
    assert len(closed_handles) == 3  # live worker handles untouched

    release.set()
    svc.shutdown()
    assert len(closed_handles) == 6
    assert set(closed_handles[3:]) == second_handles


# ---------------------------------------------------------------------------
# AUD-03: SingleLiveWorker — refuse spawn & ResetEvent while prior thread lives
# ---------------------------------------------------------------------------


def test_aud03_attach_after_join_timeout_refuses_second_worker_and_preserves_stop_signal(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker_blocked = threading.Event()
    release_worker = threading.Event()
    started_threads = 0
    reset_calls: list[int] = []
    real_reset = loopback_module.ResetEvent
    real_join = threading.Thread.join

    def tracking_reset(handle: int) -> Any:
        reset_calls.append(handle)
        return real_reset(handle)

    def fast_timeout_join(self: threading.Thread, timeout: float | None = None) -> None:
        if timeout == 2.0:
            real_join(self, timeout=0.02)
        else:
            real_join(self, timeout=timeout)

    svc = AudioVisualizerCaptureService(source="test-aud03-single-worker")
    enum = _FakeEnumerator()

    def blocked_capture_loop() -> None:
        nonlocal started_threads
        started_threads += 1
        worker_blocked.set()
        release_worker.wait(timeout=5.0)

    monkeypatch.setattr(loopback_module, "ResetEvent", tracking_reset)
    monkeypatch.setattr(threading.Thread, "join", fast_timeout_join)
    monkeypatch.setattr(loopback_module.AudioUtilities, "GetDeviceEnumerator", lambda: enum)
    monkeypatch.setattr(loopback_module.ole32, "CoInitializeEx", _co_init_ok)
    monkeypatch.setattr(loopback_module.ole32, "CoUninitialize", _co_uninit_noop)
    monkeypatch.setattr(svc, "_capture_loop", blocked_capture_loop)

    svc.attach(60, frozenset({"average"}))
    assert worker_blocked.wait(timeout=2.0)
    first_thread = svc._thread
    assert first_thread is not None
    assert started_threads == 1
    assert len(reset_calls) == 1

    # Shutdown times out while T1 is still alive
    svc.shutdown()
    assert first_thread.is_alive()
    assert svc._running is False

    # Re-attaching while T1 is still alive must NOT spawn T2 or ResetEvent(stop_event)
    svc.attach(60, frozenset({"average"}))
    assert svc._thread is first_thread
    assert svc._running is False
    assert svc._readers == []
    assert started_threads == 1
    assert len(reset_calls) == 1

    # Direct _ensure_thread() must also refuse while T1 is still alive
    assert svc._ensure_thread() is False
    assert svc._thread is first_thread
    assert len(reset_calls) == 1

    # Once T1 exits, a subsequent attach can cleanly start a single replacement thread
    release_worker.set()
    real_join(first_thread, timeout=2.0)
    assert not first_thread.is_alive()

    worker_blocked.clear()
    svc.attach(60, frozenset({"average"}))
    assert worker_blocked.wait(timeout=2.0)
    assert started_threads == 2
    svc.shutdown()


# ---------------------------------------------------------------------------
# AUD-04: NoStaleEndpointLockon — clear _endpoint on _close() and _open()
# ---------------------------------------------------------------------------


def test_aud04_reopen_clears_stale_endpoint_so_default_switch_back_is_not_dropped(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = AudioVisualizerCaptureService(source="auto")
    watcher = _RenderDeviceWatcher(svc)

    class _FakeClient:
        sample_rate = 48000
        format_summary = "48000 Hz, 2 ch, 32-bit float"

        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    class _FakeDevice:
        def __init__(self, dev_id: str) -> None:
            self._id = dev_id

        def GetId(self) -> str:
            return self._id

    try:
        # Step 1: Actively capturing on default endpoint A
        client_a = _FakeClient()
        svc._endpoint = ("A", True)
        assert svc._device_dirty is False

        # Step 2: Default switches A -> B
        watcher.on_default_device_changed(
            "eRender", EDataFlow.eRender.value, "eMultimedia", ERole.eMultimedia.value, "B"
        )
        assert svc._take_device_dirty() is True

        # Step 3: _close(client_a) must clear stale endpoint ("A", True) -> (None, True)
        assert svc._close(client_a) is None  # type: ignore[arg-type]
        assert client_a.closed is True
        assert svc.endpoint == (None, True)

        # Step 4: During _open(), GetDefaultAudioEndpoint() returns B, then before
        # device.GetId() binds ("B", True), Windows switches default back B -> A!
        class _SwitchingEnumerator:
            def GetDefaultAudioEndpoint(self, _flow: int, _role: int) -> _FakeDevice:
                watcher.on_default_device_changed(
                    "eRender", EDataFlow.eRender.value, "eMultimedia", ERole.eMultimedia.value, "A"
                )
                return _FakeDevice("B")

        def make_fake_client(_dev: Any, _ev: int) -> _FakeClient:
            return _FakeClient()

        def fake_friendly_name(_dev: Any) -> str:
            return "Speakers B"

        monkeypatch.setattr(loopback_module.AudioUtilities, "GetDeviceEnumerator", lambda: _SwitchingEnumerator())
        monkeypatch.setattr(loopback_module, "_WasapiLoopbackClient", make_fake_client)
        monkeypatch.setattr(loopback_module, "_friendly_name", fake_friendly_name)

        client_b = svc._open()
        assert client_b is not None
        # B -> A switch during _open() MUST NOT have been dropped!
        assert svc._device_dirty is True
        assert svc.endpoint == ("B", True)
    finally:
        svc.shutdown()


def test_aud04_named_source_fallback_open_failure_preserves_waiting_for_source(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = AudioVisualizerCaptureService(source="USB Headset")
    watcher = _RenderDeviceWatcher(svc)

    class _EmptyEnumerator:
        def EnumAudioEndpoints(self, _flow: int, _state: int) -> Any:
            class _Collection:
                def GetCount(self) -> int:
                    return 0

            return _Collection()

        def GetDefaultAudioEndpoint(self, _flow: int, _role: int) -> Any:
            raise COMError(-2147023728, "Element not found", (None, None, None, 0, None))

    try:
        # Simulate previously bound named source before disconnect
        svc._endpoint = ("H1", False)
        assert svc.waiting_for_source is False

        monkeypatch.setattr(loopback_module.AudioUtilities, "GetDeviceEnumerator", lambda: _EmptyEnumerator())
        assert svc._open() is None

        # _open() cleared stale ("H1", False) before _pick_device() raised COMError
        assert svc.endpoint == (None, True)
        assert svc.waiting_for_source is True

        # Re-plugging H1 now triggers request_reopen() via both on_device_added and on_device_state_changed
        watcher.on_device_added("H1")
        assert svc._take_device_dirty() is True

        watcher.on_device_state_changed("H1", "ACTIVE", DEVICE_STATE.ACTIVE.value)
        assert svc._take_device_dirty() is True
    finally:
        svc.shutdown()


# ---------------------------------------------------------------------------
# AUD-05: ValidRequestedChannels — normalize invalid monoChannel & channels
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw_channel", ["avg", "", "surround", "LEFT"])
def test_aud05_levels_normalizes_invalid_mono_channel(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, raw_channel: str
) -> None:
    class _FakeService(QObject):
        frame_ready = pyqtSignal()
        audio_started = pyqtSignal()
        audio_stopped = pyqtSignal()
        format_changed = pyqtSignal(int)

        def __init__(self) -> None:
            super().__init__()
            self.sample_rate = 48000
            self.is_active = False
            self.calls: list[tuple[Any, ...]] = []
            self.requested_mags: list[str] = []

        def attach(self, framerate: int, channels: frozenset[str]) -> None:
            self.calls.append(("attach", framerate, channels))

        def detach(self, framerate: int, channels: frozenset[str], visible: bool) -> None:
            self.calls.append(("detach", framerate, channels, visible))

        def set_reader_visible(self, visible: bool) -> None:
            self.calls.append(("visible", visible))

        def magnitudes(self, channel: str) -> list[float]:
            self.requested_mags.append(channel)
            return TONE if channel == "average" else [0.0] * len(TONE)

    fake = _FakeService()

    class _Capture:
        @staticmethod
        def instance(_source: str = "auto") -> _FakeService:
            return fake

    monkeypatch.setattr(levels_module, "AudioVisualizerCaptureService", _Capture)

    levels = AudioLevels()
    levels.setProperty("bands", 16)
    levels.setProperty("monoChannel", raw_channel)
    wait(10)

    assert fake.calls == [("attach", 60, frozenset({"average"}))]
    fake.is_active = True
    fake.audio_started.emit()
    fake.frame_ready.emit()
    wait(10)

    assert fake.requested_mags == ["average"]
    assert max(levels.property("levels")) > 0.0

    sip.delete(levels)
    assert fake.calls[-1] == ("detach", 60, frozenset({"average"}), True)


def test_aud05_loopback_normalizes_attach_detach_magnitudes_and_publish_frame(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    assert normalize_channel("left") == "left"
    assert normalize_channel("right") == "right"
    assert normalize_channel("average") == "average"
    assert normalize_channel("avg") == "average"

    svc = AudioVisualizerCaptureService(source="test-aud05-loopback")
    monkeypatch.setattr(svc, "_ensure_thread", lambda: True)
    try:
        svc._running = True
        svc.attach(60, frozenset({"avg"}))
        assert svc._wanted_channels == frozenset({"average"})

        samples = [0.5 * math.sin(i * 0.1) for i in range(FFT_SIZE)]
        with svc._lock:
            svc._ring_l.clear()
            svc._ring_l.extend(samples)
            svc._ring_r.clear()
            svc._ring_r.extend(samples)
        svc._last_emit_ns = 0
        svc._frame_pending = False

        # Must not raise KeyError and must publish usable average spectrum
        svc._publish_frame()
        assert "average" in svc._channel_mags
        assert max(svc.magnitudes("average")) > 0.0
        assert svc.magnitudes("avg") == svc.magnitudes("average")

        # Defense-in-depth: even if _wanted_channels were mutated directly, _publish_frame cannot KeyError
        with svc._lock:
            svc._wanted_channels = frozenset({"unknown_channel"})
            svc._frame_pending = False
            svc._last_emit_ns = 0
        svc._publish_frame()
        assert "unknown_channel" in svc._channel_mags

        with caplog.at_level(logging.WARNING):
            svc.detach(60, frozenset({"avg"}), True)
        assert svc._readers == []
        assert not any("detach without a matching attach" in r.message for r in caplog.records)
    finally:
        svc.shutdown()


# ---------------------------------------------------------------------------
# AUD-06: SampleRateSubscriptionOrder — reconcile rate changed before connect
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stereo", [False, True], ids=["mono", "stereo"])
def test_aud06_levels_reconciles_sample_rate_changed_before_format_signal_connect(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, stereo: bool
) -> None:
    class _RacyRateService(QObject):
        frame_ready = pyqtSignal()
        audio_started = pyqtSignal()
        audio_stopped = pyqtSignal()
        format_changed = pyqtSignal(int)

        def __init__(self) -> None:
            super().__init__()
            self._rate = 48000
            self._reads = 0
            self.is_active = True

        @property
        def sample_rate(self) -> int:
            self._reads += 1
            if self._reads == 1:
                # First read happens while building SpectrumAnalyzer before format_changed.connect().
                # Simulate capture thread switching to 96 kHz and emitting format_changed in that window.
                old = self._rate
                self._rate = 96000
                self.format_changed.emit(96000)
                return old
            return self._rate

        def attach(self, _framerate: int, _channels: frozenset[str]) -> None:
            pass

        def detach(self, _framerate: int, _channels: frozenset[str], _visible: bool) -> None:
            pass

        def set_reader_visible(self, _visible: bool) -> None:
            pass

        def magnitudes(self, _channel: str) -> list[float]:
            return [0.0] * (FFT_SIZE // 2)

    fake = _RacyRateService()

    class _Capture:
        @staticmethod
        def instance(_source: str = "auto") -> _RacyRateService:
            return fake

    monkeypatch.setattr(levels_module, "AudioVisualizerCaptureService", _Capture)

    levels = AudioLevels()
    levels.setProperty("bands", 16)
    levels.setProperty("stereo", stereo)
    wait(10)

    assert levels._left is not None
    assert levels._left.sample_rate == 96000
    if stereo:
        assert levels._right is not None
        assert levels._right.sample_rate == 96000

    # Subsequent format_changed signals also propagate normally
    fake.format_changed.emit(44100)
    wait(5)
    assert levels._left.sample_rate == 44100
    if stereo:
        assert levels._right is not None
        assert levels._right.sample_rate == 44100

    sip.delete(levels)
