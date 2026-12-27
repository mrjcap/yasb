# pyright: reportPrivateUsage=false

from __future__ import annotations

import threading
from collections.abc import Callable
from ctypes import COMError
from types import SimpleNamespace
from typing import Any

import pytest
from pycaw.constants import DEVICE_STATE
from pycaw.pycaw import EDataFlow, ERole
from PyQt6 import sip
from PyQt6.QtGui import QGuiApplication

from core.services.microphone import service as mic_module
from core.services.volume import service as vol_module


def _noop_coinit(flags: int | None = None) -> None:
    pass


def _noop_couninit() -> None:
    pass


def _identity_device(dev: Any) -> Any:
    return dev


class _FakeEndpointVolume:
    def __init__(self, device_id: str) -> None:
        self.device_id = device_id
        self.registered: list[Any] = []
        self.unregistered: list[Any] = []
        self.fail_register = False
        self.fail_unregister = False

    def RegisterControlChangeNotify(self, callback: Any) -> None:
        if self.fail_register:
            raise COMError(-2004287484, "AUDCLNT_E_DEVICE_INVALIDATED", (None, None, None, None, None))
        self.registered.append(callback)

    def UnregisterControlChangeNotify(self, callback: Any) -> None:
        if self.fail_unregister:
            raise COMError(-2004287484, "AUDCLNT_E_DEVICE_INVALIDATED", (None, None, None, None, None))
        self.unregistered.append(callback)


class _FakeEndpoint:
    def __init__(self, device_id: str, name: str) -> None:
        self.id = device_id
        self.FriendlyName = name
        self.EndpointVolume = _FakeEndpointVolume(device_id)

    def GetId(self) -> str:
        return self.id


class _FakeEnumerator:
    def __init__(self, flow: int, default_by_role: dict[int, _FakeEndpoint | None]) -> None:
        self.flow = flow
        self.default_by_role = default_by_role
        self.registered_callbacks: list[Any] = []
        self.unregistered_callbacks: list[Any] = []
        self.fail_register = False
        self.fail_unregister = False
        self.queried_roles: list[tuple[int, int]] = []

    def RegisterEndpointNotificationCallback(self, callback: Any) -> None:
        if self.fail_register:
            raise COMError(-2147467259, "E_FAIL", (None, None, None, None, None))
        self.registered_callbacks.append(callback)

    def UnregisterEndpointNotificationCallback(self, callback: Any) -> None:
        if self.fail_unregister:
            raise COMError(-2147467259, "E_FAIL", (None, None, None, None, None))
        self.unregistered_callbacks.append(callback)

    def GetDefaultAudioEndpoint(self, data_flow: int, role: int) -> _FakeEndpoint:
        self.queried_roles.append((data_flow, role))
        if data_flow != self.flow:
            raise OSError("wrong data flow")
        endpoint = self.default_by_role.get(role)
        if endpoint is None:
            raise OSError("no default device")
        return endpoint


class _FakeWidget:
    def __init__(self) -> None:
        self.volume_changes = 0
        self.device_changes = 0

    def on_output_volume_changed(self) -> None:
        self.volume_changes += 1

    def on_output_device_changed(self) -> None:
        self.device_changes += 1

    def on_input_volume_changed(self) -> None:
        self.volume_changes += 1

    def on_input_device_changed(self) -> None:
        self.device_changes += 1


def _make_volume_service(
    monkeypatch: pytest.MonkeyPatch,
    enumerator: _FakeEnumerator | None,
    active_outputs: Callable[[], list[tuple[str, str | None]]],
) -> vol_module.AudioOutputService:
    monkeypatch.setattr(vol_module.AudioUtilities, "GetDeviceEnumerator", lambda: enumerator)
    monkeypatch.setattr(vol_module, "_audio_device", _identity_device)
    monkeypatch.setattr(vol_module, "_active_outputs", active_outputs)
    monkeypatch.setattr(vol_module.AudioOutputService, "_instance", None)
    return vol_module.AudioOutputService()


def _make_mic_service(
    monkeypatch: pytest.MonkeyPatch,
    enumerator: _FakeEnumerator | None,
    active_inputs: Callable[[], list[tuple[str, str | None]]],
) -> mic_module.AudioInputService:
    monkeypatch.setattr(mic_module.AudioUtilities, "GetDeviceEnumerator", lambda: enumerator)
    monkeypatch.setattr(mic_module.AudioUtilities, "CreateDevice", _identity_device)
    monkeypatch.setattr(mic_module, "_active_inputs", active_inputs)
    monkeypatch.setattr(mic_module.AudioInputService, "_instance", None)
    return mic_module.AudioInputService()


# ---- BUG-12-01: Worker thread COM lifecycle & no cross-thread COM pointer publishing ----


def test_volume_prefetch_initializes_and_uninitializes_com_on_worker_thread(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, int]] = []
    done = threading.Event()
    main_tid = threading.get_ident()
    fail_once = {"flag": False}

    def fake_coinit(flags: int | None = None) -> None:
        assert flags == vol_module.comtypes.COINIT_MULTITHREADED
        events.append(("coinit", threading.get_ident()))

    def fake_couninit() -> None:
        events.append(("couninit", threading.get_ident()))
        done.set()

    def fake_active_outputs() -> list[tuple[str, str | None]]:
        events.append(("enumerate", threading.get_ident()))
        if fail_once["flag"]:
            raise RuntimeError("transient COM failure")
        return [("d1", "Speakers")]

    monkeypatch.setattr(vol_module.comtypes, "CoInitializeEx", fake_coinit)
    monkeypatch.setattr(vol_module.comtypes, "CoUninitialize", fake_couninit)

    service = _make_volume_service(monkeypatch, None, fake_active_outputs)
    try:
        service._initialize_audio()
        assert done.wait(timeout=3.0)
        assert [name for name, _ in events] == ["coinit", "enumerate", "couninit"]
        worker_tids = {tid for _, tid in events}
        assert len(worker_tids) == 1
        assert main_tid not in worker_tids
        assert service._cached_devices == [("d1", "Speakers")]

        # Even when enumeration fails, CoUninitialize still runs and _initializing resets.
        events.clear()
        done.clear()
        service._invalidate_cache()
        fail_once["flag"] = True
        service._initialize_audio()
        assert done.wait(timeout=3.0)
        assert [name for name, _ in events] == ["coinit", "enumerate", "couninit"]
        # Wait briefly for finally to clear _initializing after CoUninitialize
        for _ in range(50):
            if not service._initializing:
                break
            threading.Event().wait(0.01)
        assert service._initializing is False
    finally:
        sip.delete(service)


def test_microphone_prefetch_initializes_com_and_never_publishes_com_pointers_from_worker(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, int]] = []
    started = threading.Event()
    release = threading.Event()
    done = threading.Event()
    main_tid = threading.get_ident()
    get_mic_calls = 0

    def fake_coinit(flags: int | None = None) -> None:
        assert flags == mic_module.comtypes.COINIT_MULTITHREADED
        events.append(("coinit", threading.get_ident()))

    def fake_couninit() -> None:
        events.append(("couninit", threading.get_ident()))
        done.set()

    def fake_active_inputs() -> list[tuple[str, str | None]]:
        events.append(("enumerate", threading.get_ident()))
        started.set()
        assert release.wait(timeout=3.0)
        return [("m1", "USB Mic")]

    monkeypatch.setattr(mic_module.comtypes, "CoInitializeEx", fake_coinit)
    monkeypatch.setattr(mic_module.comtypes, "CoUninitialize", fake_couninit)

    service = _make_mic_service(monkeypatch, None, fake_active_inputs)

    def forbidden_get_mic() -> Any:
        nonlocal get_mic_calls
        get_mic_calls += 1
        raise AssertionError("_get_microphone_device must not be called from prefetch worker")

    monkeypatch.setattr(service, "_get_microphone_device", forbidden_get_mic)

    try:
        service._initialize_audio()
        assert started.wait(timeout=3.0)
        # Second call while worker is in-flight must be suppressed by _initializing guard.
        service._initialize_audio()
        release.set()
        assert done.wait(timeout=3.0)

        assert [name for name, _ in events] == ["coinit", "enumerate", "couninit"]
        worker_tids = {tid for _, tid in events}
        assert len(worker_tids) == 1
        assert main_tid not in worker_tids
        assert get_mic_calls == 0
        assert service._cached_microphone is None
        assert service._microphone_interface is None
        assert service._cached_devices == [("m1", "USB Mic")]
    finally:
        sip.delete(service)


@pytest.mark.parametrize("kind", ["volume", "microphone"])
def test_prefetch_handles_rpc_e_changed_mode_without_calling_co_uninitialize(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    couninit_calls = 0

    def inline_thread(*, target: Callable[[], None], daemon: bool) -> SimpleNamespace:
        return SimpleNamespace(start=target)

    def raise_changed_mode(flags: int | None = None) -> None:
        err = OSError("Cannot change thread mode after it is set")
        err.winerror = -2147417850
        raise err

    def fake_couninit() -> None:
        nonlocal couninit_calls
        couninit_calls += 1

    if kind == "volume":
        monkeypatch.setattr(vol_module, "threading", SimpleNamespace(Lock=threading.Lock, Thread=inline_thread))
        monkeypatch.setattr(vol_module.comtypes, "CoInitializeEx", raise_changed_mode)
        monkeypatch.setattr(vol_module.comtypes, "CoUninitialize", fake_couninit)
        service: Any = _make_volume_service(monkeypatch, None, lambda: [("d1", "Speakers")])
    else:
        monkeypatch.setattr(mic_module, "threading", SimpleNamespace(Lock=threading.Lock, Thread=inline_thread))
        monkeypatch.setattr(mic_module.comtypes, "CoInitializeEx", raise_changed_mode)
        monkeypatch.setattr(mic_module.comtypes, "CoUninitialize", fake_couninit)
        service = _make_mic_service(monkeypatch, None, lambda: [("m1", "USB Mic")])

    try:
        service._initialize_audio()
        assert couninit_calls == 0
        assert service._cached_devices == ([("d1", "Speakers")] if kind == "volume" else [("m1", "USB Mic")])
        assert service._initializing is False
    finally:
        sip.delete(service)


# ---- BUG-12-02: No worker overwrite of microphone interface or stale device cache ----


def test_microphone_device_change_cannot_be_overwritten_by_in_flight_prefetch_worker(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    d1 = _FakeEndpoint("d1", "Mic 1")
    d2 = _FakeEndpoint("d2", "Mic 2")
    enumerator = _FakeEnumerator(EDataFlow.eCapture.value, {ERole.eMultimedia.value: d1, ERole.eConsole.value: d1})

    worker_entered = threading.Event()
    worker_release = threading.Event()
    worker_done = threading.Event()
    call_count = 0

    def fake_active_inputs() -> list[tuple[str, str | None]]:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            worker_entered.set()
            assert worker_release.wait(timeout=3.0)
            return [("d1", "Mic 1")]
        return [("d2", "Mic 2")]

    def fake_coinit(flags: int | None = None) -> None:
        pass

    def fake_couninit() -> None:
        worker_done.set()

    monkeypatch.setattr(mic_module.comtypes, "CoInitializeEx", fake_coinit)
    monkeypatch.setattr(mic_module.comtypes, "CoUninitialize", fake_couninit)

    service = _make_mic_service(monkeypatch, enumerator, fake_active_inputs)
    widget = _FakeWidget()
    try:
        service.register_widget(widget)
        assert worker_entered.wait(timeout=3.0)
        assert service._cached_microphone is d1
        assert service._microphone_interface is d1.EndpointVolume

        # Switch OS default microphone d1 -> d2 while prefetch worker is mid-flight.
        enumerator.default_by_role[ERole.eMultimedia.value] = d2
        enumerator.default_by_role[ERole.eConsole.value] = d2
        service._on_device_change()

        # Release the pre-swap worker and wait for it to finish.
        worker_release.set()
        assert worker_done.wait(timeout=3.0)

        # Cached microphone, volume interface, and volume callback must all belong to d2.
        assert service._cached_microphone is d2
        assert service._microphone_interface is d2.EndpointVolume
        assert service._volume_callback is not None
        assert service._volume_callback in d2.EndpointVolume.registered
        assert service._volume_callback not in d1.EndpointVolume.registered
        # Stale worker snapshot [("d1", "Mic 1")] must be discarded because generation incremented.
        assert service._cached_devices != [("d1", "Mic 1")]
        assert service.get_all_devices() == [("d2", "Mic 2")]
    finally:
        sip.delete(service)


def test_volume_in_flight_prefetch_discarded_after_invalidate_cache(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker_entered = threading.Event()
    worker_release = threading.Event()
    worker_done = threading.Event()

    def fake_active_outputs() -> list[tuple[str, str | None]]:
        worker_entered.set()
        assert worker_release.wait(timeout=3.0)
        return [("stale", "Stale Output")]

    monkeypatch.setattr(vol_module.comtypes, "CoInitializeEx", _noop_coinit)
    monkeypatch.setattr(vol_module.comtypes, "CoUninitialize", worker_done.set)

    service = _make_volume_service(monkeypatch, None, fake_active_outputs)
    try:
        service._initialize_audio()
        assert worker_entered.wait(timeout=3.0)
        service._invalidate_cache()
        worker_release.set()
        assert worker_done.wait(timeout=3.0)
        assert service._cached_devices is None
    finally:
        sip.delete(service)


# ---- BUG-12-03: Isolated COM callback registration/unregistration without ghost/leaked handles ----


def test_microphone_register_callbacks_isolated_and_no_ghost_handles_on_com_error(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    d1 = _FakeEndpoint("d1", "Mic 1")
    enumerator = _FakeEnumerator(EDataFlow.eCapture.value, {ERole.eMultimedia.value: d1})
    enumerator.fail_register = True

    service = _make_mic_service(monkeypatch, enumerator, lambda: [("d1", "Mic 1")])
    try:
        # 1) Device callback registration fails -> no ghost _device_callback, volume callback still registers.
        service._register_callbacks()
        assert service._device_callback is None
        assert service._volume_callback is not None
        assert service._volume_callback in d1.EndpointVolume.registered

        # 2) Volume callback registration fails -> no ghost _volume_callback, retry later succeeds.
        service._unregister_callbacks()
        enumerator.fail_register = False
        d1.EndpointVolume.fail_register = True
        service._register_callbacks()
        assert service._device_callback is not None
        assert service._volume_callback is None

        # Same guarantee inside _on_device_change(): failure leaves _volume_callback as None.
        widget = _FakeWidget()
        service._widgets.append(widget)
        service._on_device_change()
        assert service._volume_callback is None

        # Once COM recovers, registration succeeds without being blocked by a ghost handle.
        d1.EndpointVolume.fail_register = False
        service._register_volume_callback()
        assert service._volume_callback is not None
        assert service._volume_callback in d1.EndpointVolume.registered
    finally:
        sip.delete(service)


def test_microphone_unregister_callbacks_isolated_and_clears_handles_on_com_error(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    d1 = _FakeEndpoint("d1", "Mic 1")
    enumerator = _FakeEnumerator(EDataFlow.eCapture.value, {ERole.eMultimedia.value: d1})

    service = _make_mic_service(monkeypatch, enumerator, lambda: [("d1", "Mic 1")])
    try:
        service._register_callbacks()
        assert service._device_callback is not None
        assert service._volume_callback is not None
        registered_vol_cb = service._volume_callback

        # 1) Device callback unregistration raises -> _device_callback still cleared AND volume callback still unregistered.
        enumerator.fail_unregister = True
        service._unregister_callbacks()
        assert service._device_callback is None
        assert service._volume_callback is None
        assert registered_vol_cb in d1.EndpointVolume.unregistered

        # 2) Volume callback unregistration raises -> _volume_callback still cleared (no ghost handle).
        enumerator.fail_unregister = False
        service._register_callbacks()
        assert service._volume_callback is not None
        d1.EndpointVolume.fail_unregister = True
        service._unregister_callbacks()
        assert service._device_callback is None
        assert service._volume_callback is None
    finally:
        sip.delete(service)


# ---- BUG-12-04: Fresh cache and interface after 0-widget gap ----


@pytest.mark.parametrize("kind", ["volume", "microphone"])
def test_resubscribe_after_zero_widget_gap_resolves_fresh_os_endpoint(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    flow = EDataFlow.eRender.value if kind == "volume" else EDataFlow.eCapture.value
    d1 = _FakeEndpoint("d1", "Device 1")
    d2 = _FakeEndpoint("d2", "Device 2")
    enumerator = _FakeEnumerator(flow, {ERole.eMultimedia.value: d1, ERole.eConsole.value: d1})
    active_list = [("d1", "Device 1")]

    def inline_thread(*, target: Callable[[], None], daemon: bool) -> SimpleNamespace:
        return SimpleNamespace(start=target)

    if kind == "volume":
        monkeypatch.setattr(vol_module, "threading", SimpleNamespace(Lock=threading.Lock, Thread=inline_thread))
        monkeypatch.setattr(vol_module.comtypes, "CoInitializeEx", _noop_coinit)
        monkeypatch.setattr(vol_module.comtypes, "CoUninitialize", _noop_couninit)
        service: Any = _make_volume_service(monkeypatch, enumerator, lambda: list(active_list))
    else:
        monkeypatch.setattr(mic_module, "threading", SimpleNamespace(Lock=threading.Lock, Thread=inline_thread))
        monkeypatch.setattr(mic_module.comtypes, "CoInitializeEx", _noop_coinit)
        monkeypatch.setattr(mic_module.comtypes, "CoUninitialize", _noop_couninit)
        service = _make_mic_service(monkeypatch, enumerator, lambda: list(active_list))

    w1 = _FakeWidget()
    w2 = _FakeWidget()
    try:
        service.register_widget(w1)
        if kind == "volume":
            assert service._cached_speakers is d1
            assert service._volume_interface is d1.EndpointVolume
        else:
            assert service._cached_microphone is d1
            assert service._microphone_interface is d1.EndpointVolume
        assert service._cached_devices == [("d1", "Device 1")]

        # Last widget unregisters: callbacks detached AND cached device/devices/interface cleared.
        service.unregister_widget(w1)
        assert service._device_callback is None
        assert service._volume_callback is None
        assert service._cached_devices is None
        if kind == "volume":
            assert service._cached_speakers is None
            assert service._volume_interface is None
            assert service._speakers_checked is False
        else:
            assert service._cached_microphone is None
            assert service._microphone_interface is None
            assert service._microphone_checked is False

        # OS swaps device d1 -> d2 while 0 widgets are attached (no notifications received).
        enumerator.default_by_role[ERole.eMultimedia.value] = d2
        enumerator.default_by_role[ERole.eConsole.value] = d2
        active_list[:] = [("d2", "Device 2")]

        # New widget registers: must bind freshly to d2, never stale d1.
        service.register_widget(w2)
        if kind == "volume":
            assert service._cached_speakers is d2
            assert service._volume_interface is d2.EndpointVolume
        else:
            assert service._cached_microphone is d2
            assert service._microphone_interface is d2.EndpointVolume
        assert service._volume_callback in d2.EndpointVolume.registered
        assert service.get_all_devices() == [("d2", "Device 2")]
    finally:
        sip.delete(service)


@pytest.mark.parametrize("kind", ["volume", "microphone"])
def test_resubscribe_after_zero_widget_gap_recovers_from_no_device_state(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    flow = EDataFlow.eRender.value if kind == "volume" else EDataFlow.eCapture.value
    d1 = _FakeEndpoint("d1", "Plugged Device")
    enumerator = _FakeEnumerator(flow, {ERole.eMultimedia.value: None})

    def inline_thread(*, target: Callable[[], None], daemon: bool) -> SimpleNamespace:
        return SimpleNamespace(start=target)

    if kind == "volume":
        monkeypatch.setattr(vol_module, "threading", SimpleNamespace(Lock=threading.Lock, Thread=inline_thread))
        monkeypatch.setattr(vol_module.comtypes, "CoInitializeEx", _noop_coinit)
        monkeypatch.setattr(vol_module.comtypes, "CoUninitialize", _noop_couninit)
        service: Any = _make_volume_service(monkeypatch, enumerator, lambda: [])
    else:
        monkeypatch.setattr(mic_module, "threading", SimpleNamespace(Lock=threading.Lock, Thread=inline_thread))
        monkeypatch.setattr(mic_module.comtypes, "CoInitializeEx", _noop_coinit)
        monkeypatch.setattr(mic_module.comtypes, "CoUninitialize", _noop_couninit)
        service = _make_mic_service(monkeypatch, enumerator, lambda: [])

    w1 = _FakeWidget()
    w2 = _FakeWidget()
    try:
        service.register_widget(w1)
        assert service._volume_callback is None
        service.unregister_widget(w1)

        # Device attaches during the 0-widget gap.
        enumerator.default_by_role[ERole.eMultimedia.value] = d1
        service.register_widget(w2)
        if kind == "volume":
            assert service._cached_speakers is d1
            assert service._volume_interface is d1.EndpointVolume
        else:
            assert service._cached_microphone is d1
            assert service._microphone_interface is d1.EndpointVolume
        assert service._volume_callback in d1.EndpointVolume.registered
    finally:
        sip.delete(service)


# ---- BUG-12-05: Sole USB endpoint removal, NOTPRESENT (4), OnDeviceRemoved / OnDeviceAdded ----


@pytest.mark.parametrize("kind", ["volume", "microphone"])
def test_sole_usb_device_removal_and_replug_not_dropped(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    flow = EDataFlow.eRender.value if kind == "volume" else EDataFlow.eCapture.value
    d1 = _FakeEndpoint("usb1", "USB Audio")
    enumerator = _FakeEnumerator(flow, {ERole.eMultimedia.value: d1})

    def inline_thread(*, target: Callable[[], None], daemon: bool) -> SimpleNamespace:
        return SimpleNamespace(start=target)

    if kind == "volume":
        monkeypatch.setattr(vol_module, "threading", SimpleNamespace(Lock=threading.Lock, Thread=inline_thread))
        monkeypatch.setattr(vol_module.comtypes, "CoInitializeEx", _noop_coinit)
        monkeypatch.setattr(vol_module.comtypes, "CoUninitialize", _noop_couninit)
        service: Any = _make_volume_service(monkeypatch, enumerator, lambda: [("usb1", "USB Audio")])
    else:
        monkeypatch.setattr(mic_module, "threading", SimpleNamespace(Lock=threading.Lock, Thread=inline_thread))
        monkeypatch.setattr(mic_module.comtypes, "CoInitializeEx", _noop_coinit)
        monkeypatch.setattr(mic_module.comtypes, "CoUninitialize", _noop_couninit)
        service = _make_mic_service(monkeypatch, enumerator, lambda: [("usb1", "USB Audio")])

    emitted: list[bool] = []
    service.device_change_requested.connect(lambda: emitted.append(True))

    widget = _FakeWidget()
    try:
        service.register_widget(widget)
        cb = service._device_callback
        assert cb is not None

        # 1) Sole USB device unplug delivers default_device_id=None on a fresh callback: must NOT be dropped!
        enumerator.default_by_role[ERole.eMultimedia.value] = None
        cb.on_default_device_changed("flow", flow, "eMultimedia", ERole.eMultimedia.value, None)
        assert len(emitted) == 1
        assert service._volume_callback is None
        assert (service._volume_interface if kind == "volume" else service._microphone_interface) is None

        # Duplicate None right after is deduplicated.
        cb.on_default_device_changed("flow", flow, "eMultimedia", ERole.eMultimedia.value, None)
        assert len(emitted) == 1

        # 2) DEVICE_STATE.NOTPRESENT (4) must trigger notification and clear ACTIVE dedup state so replug works.
        cb.on_device_state_changed("usb1", "Active", DEVICE_STATE.ACTIVE.value)
        assert len(emitted) == 2
        cb.on_device_state_changed("usb1", "NotPresent", DEVICE_STATE.NOTPRESENT.value)
        assert len(emitted) == 3
        cb.on_device_state_changed("usb1", "Active", DEVICE_STATE.ACTIVE.value)
        assert len(emitted) == 4

        # 3) OnDeviceRemoved and OnDeviceAdded must both emit and reset stale state/device-id tracking.
        cb.on_default_device_changed("flow", flow, "eMultimedia", ERole.eMultimedia.value, "usb1")
        assert len(emitted) == 5
        cb.on_device_removed("usb1")
        assert len(emitted) == 6
        assert "usb1" not in cb._last_state_changes
        cb.on_device_added("usb1")
        assert len(emitted) == 7
        # Re-setting default to "usb1" after removal must not be dropped by stale _last_device_id == "usb1".
        cb.on_default_device_changed("flow", flow, "eMultimedia", ERole.eMultimedia.value, "usb1")
        assert len(emitted) == 8
    finally:
        sip.delete(service)


# ---- BUG-12-06: Consistent ERole.eMultimedia & multi-role set_default_device ----


@pytest.mark.parametrize("kind", ["volume", "microphone"])
def test_role_consistency_and_sequential_role_switch(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    flow = EDataFlow.eRender.value if kind == "volume" else EDataFlow.eCapture.value
    d1 = _FakeEndpoint("d1", "Device 1")
    d2 = _FakeEndpoint("d2", "Device 2")
    enumerator = _FakeEnumerator(flow, {ERole.eConsole.value: d1, ERole.eMultimedia.value: d1})
    set_default_calls: list[tuple[str, list[ERole]]] = []

    def inline_thread(*, target: Callable[[], None], daemon: bool) -> SimpleNamespace:
        return SimpleNamespace(start=target)

    def fake_set_default(device_id: str, roles: list[ERole] | None = None) -> None:
        set_default_calls.append((device_id, list(roles or [])))

    if kind == "volume":
        monkeypatch.setattr(vol_module, "threading", SimpleNamespace(Lock=threading.Lock, Thread=inline_thread))
        monkeypatch.setattr(vol_module.comtypes, "CoInitializeEx", _noop_coinit)
        monkeypatch.setattr(vol_module.comtypes, "CoUninitialize", _noop_couninit)
        monkeypatch.setattr(vol_module.AudioUtilities, "SetDefaultDevice", fake_set_default)
        service: Any = _make_volume_service(monkeypatch, enumerator, lambda: [("d1", "Device 1"), ("d2", "Device 2")])
    else:
        monkeypatch.setattr(mic_module, "threading", SimpleNamespace(Lock=threading.Lock, Thread=inline_thread))
        monkeypatch.setattr(mic_module.comtypes, "CoInitializeEx", _noop_coinit)
        monkeypatch.setattr(mic_module.comtypes, "CoUninitialize", _noop_couninit)
        monkeypatch.setattr(mic_module.AudioUtilities, "SetDefaultDevice", fake_set_default)
        service = _make_mic_service(monkeypatch, enumerator, lambda: [("d1", "Device 1"), ("d2", "Device 2")])

    widget = _FakeWidget()
    try:
        service.register_widget(widget)
        cb = service._device_callback
        assert cb is not None

        # set_default_device updates eConsole, eMultimedia, and eCommunications together.
        assert service.set_default_device("d2") is True
        assert set_default_calls == [("d2", [ERole.eConsole, ERole.eMultimedia, ERole.eCommunications])]

        # Sequential OS role switch: eConsole changes first while eMultimedia is still d1.
        enumerator.default_by_role[ERole.eConsole.value] = d2
        cb.on_default_device_changed("flow", flow, "eConsole", ERole.eConsole.value, "d2")
        assert widget.device_changes == 0
        assert service.get_default_device_id() == "d1"
        assert (service._volume_interface if kind == "volume" else service._microphone_interface) is d1.EndpointVolume

        # Step 2: eMultimedia catches up to d2 -> callback fires and service rebinds to d2.
        enumerator.default_by_role[ERole.eMultimedia.value] = d2
        cb.on_default_device_changed("flow", flow, "eMultimedia", ERole.eMultimedia.value, "d2")
        assert widget.device_changes == 1
        assert service.get_default_device_id() == "d2"
        if kind == "volume":
            assert service._cached_speakers is d2
            assert service._volume_interface is d2.EndpointVolume
        else:
            assert service._cached_microphone is d2
            assert service._microphone_interface is d2.EndpointVolume
        assert service._volume_callback in d2.EndpointVolume.registered
    finally:
        sip.delete(service)


@pytest.mark.parametrize("kind", ["volume", "microphone"])
def test_queued_device_change_after_last_widget_unregisters_stays_idle(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    flow = EDataFlow.eRender.value if kind == "volume" else EDataFlow.eCapture.value
    d1 = _FakeEndpoint("d1", "Device 1")
    enumerator = _FakeEnumerator(flow, {ERole.eMultimedia.value: d1})
    enumerate_calls = 0

    def inline_thread(*, target: Callable[[], None], daemon: bool) -> SimpleNamespace:
        return SimpleNamespace(start=target)

    def active_list() -> list[tuple[str, str | None]]:
        nonlocal enumerate_calls
        enumerate_calls += 1
        return [("d1", "Device 1")]

    if kind == "volume":
        monkeypatch.setattr(vol_module, "threading", SimpleNamespace(Lock=threading.Lock, Thread=inline_thread))
        monkeypatch.setattr(vol_module.comtypes, "CoInitializeEx", _noop_coinit)
        monkeypatch.setattr(vol_module.comtypes, "CoUninitialize", _noop_couninit)
        service: Any = _make_volume_service(monkeypatch, enumerator, active_list)
    else:
        monkeypatch.setattr(mic_module, "threading", SimpleNamespace(Lock=threading.Lock, Thread=inline_thread))
        monkeypatch.setattr(mic_module.comtypes, "CoInitializeEx", _noop_coinit)
        monkeypatch.setattr(mic_module.comtypes, "CoUninitialize", _noop_couninit)
        service = _make_mic_service(monkeypatch, enumerator, active_list)

    widget = _FakeWidget()
    try:
        service.register_widget(widget)
        calls_before_unregister = enumerate_calls
        service.unregister_widget(widget)

        # Queued _on_device_change executing after 0 widgets must not register callbacks or repopulate cache.
        service._on_device_change()
        assert service._volume_callback is None
        assert service._cached_devices is None
        assert (service._volume_interface if kind == "volume" else service._microphone_interface) is None
        assert enumerate_calls == calls_before_unregister
    finally:
        sip.delete(service)
