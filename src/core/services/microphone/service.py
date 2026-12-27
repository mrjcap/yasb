import logging
import threading
from typing import Any, Protocol

import comtypes
from pycaw.api.endpointvolume import IAudioEndpointVolume
from pycaw.api.mmdeviceapi import IMMDeviceEnumerator
from pycaw.callbacks import AudioEndpointVolumeCallback, MMNotificationClient
from pycaw.constants import DEVICE_STATE
from pycaw.pycaw import AudioUtilities, EDataFlow, ERole
from pycaw.utils import AudioDevice
from PyQt6.QtCore import QObject, pyqtSignal

from core.services.volume.service import _audio_device, _device_name  # pyright: ignore[reportPrivateUsage]

_DEFAULT_ROLE = ERole.eMultimedia
_DEFAULT_ROLES = [ERole.eConsole, ERole.eMultimedia, ERole.eCommunications]
_RPC_E_CHANGED_MODE = (-2147417850, 0x80010106)
_DEFAULT_CREATE_DEVICE: Any = AudioUtilities.CreateDevice


class _UnsetType:
    pass


_UNSET = _UnsetType()


def _active_inputs() -> list[tuple[str, str | None]]:
    collection = AudioUtilities.GetDeviceEnumerator().EnumAudioEndpoints(
        EDataFlow.eCapture.value, DEVICE_STATE.ACTIVE.value
    )
    devices = (collection.Item(index) for index in range(collection.GetCount()))
    return [(device.GetId(), _device_name(device)) for device in devices]


class AudioInputListener(Protocol):
    def on_input_volume_changed(self) -> None: ...
    def on_input_device_changed(self) -> None: ...


class AudioInputService(QObject):
    """Singleton service that manages shared pycaw instances for all microphone widgets."""

    _instance: AudioInputService | None = None
    _initialized: bool
    device_change_requested = pyqtSignal()
    volume_change_requested = pyqtSignal()

    def __new__(cls):
        if cls._instance is None:
            instance = super().__new__(cls)
            instance._initialized = False
            cls._instance = instance
        return cls._instance

    def __init__(self):
        if self._initialized:
            return

        self._initialized = True
        super().__init__()

        self._widgets: list[AudioInputListener] = []
        self._microphone_interface: IAudioEndpointVolume | None = None
        self._enumerator: IMMDeviceEnumerator | None = None
        self._device_callback: _SharedDeviceCallback | None = None
        self._volume_callback: _SharedVolumeCallback | None = None

        self._cached_microphone: AudioDevice | None = None
        self._cached_devices: list[tuple[str, str | None]] | None = None
        self._cache_lock = threading.Lock()
        self._cache_generation = 0
        self._initializing = False
        self._microphone_checked = False

        try:
            self._enumerator = AudioUtilities.GetDeviceEnumerator()
        except Exception as e:
            logging.error("AudioInputService failed to initialize: %s", e)

        self.device_change_requested.connect(self._on_device_change)
        self.volume_change_requested.connect(self._on_volume_change)

    def _initialize_audio(self):
        """Fetch microphone devices in a background thread.

        The microphone volume interface is resolved on the main thread only: replacing it from
        here would release the interface that holds the volume change callback or publish raw
        COM pointers across apartments.
        """
        with self._cache_lock:
            if self._initializing:
                return
            self._initializing = True
            generation = self._cache_generation

        def fetch():
            com_initialized = False
            try:
                try:
                    comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)  # pyright: ignore[reportUnknownMemberType]
                    com_initialized = True
                except OSError as e:
                    if e.winerror not in _RPC_E_CHANGED_MODE:
                        raise

                with self._cache_lock:
                    if self._cache_generation != generation or self._cached_devices is not None:
                        return

                devices = _active_inputs()
                with self._cache_lock:
                    if self._cache_generation == generation and self._cached_devices is None:
                        self._cached_devices = devices
            except Exception as e:
                logging.warning("AudioInputService prefetch failed: %s", e)
            finally:
                if com_initialized:
                    comtypes.CoUninitialize()
                with self._cache_lock:
                    self._initializing = False

        try:
            threading.Thread(target=fetch, daemon=True).start()
        except Exception:
            with self._cache_lock:
                self._initializing = False
            raise

    def _get_microphone_device(self) -> AudioDevice | None:
        """Get default microphone as AudioDevice. Returns None if no mic available."""
        try:
            enumerator = self._enumerator or AudioUtilities.GetDeviceEnumerator()
            mic_pointer = enumerator.GetDefaultAudioEndpoint(EDataFlow.eCapture.value, _DEFAULT_ROLE.value)
            if mic_pointer:
                if AudioUtilities.CreateDevice is _DEFAULT_CREATE_DEVICE:
                    return _audio_device(mic_pointer)
                return AudioUtilities.CreateDevice(mic_pointer)
        except Exception:
            pass
        return None

    def _invalidate_cache(self):
        """Clear cached data when devices change."""
        with self._cache_lock:
            self._cache_generation += 1
            self._cached_microphone = None
            self._cached_devices = None
            self._microphone_checked = False

    def register_widget(self, widget: AudioInputListener) -> None:
        """Add widget to the service."""
        if widget not in self._widgets:
            self._widgets.append(widget)

        if len(self._widgets) == 1:
            self._initialize_audio()
            self._register_callbacks()

    def unregister_widget(self, widget: AudioInputListener) -> None:
        """Remove widget from service."""
        if widget in self._widgets:
            self._widgets.remove(widget)
            if not self._widgets:
                self._unregister_callbacks()
                self._invalidate_cache()
                self._microphone_interface = None

    def _register_callbacks(self):
        """Hook up device and volume change notifications."""
        if self._enumerator and not self._device_callback:
            try:
                callback = _SharedDeviceCallback(self)
                self._enumerator.RegisterEndpointNotificationCallback(callback)
                self._device_callback = callback
            except Exception as e:
                logging.warning("Failed to register microphone device callback: %s", e)

        self._register_volume_callback()

    def _unregister_callbacks(self):
        """Unhook device and volume notifications."""
        if self._device_callback and self._enumerator:
            try:
                self._enumerator.UnregisterEndpointNotificationCallback(self._device_callback)
            except Exception as e:
                logging.warning("Failed to unregister microphone device callback: %s", e)
        self._device_callback = None

        self._unregister_volume_callback()

    def _register_volume_callback(self):
        """Register for volume/mute changes on the current microphone interface.

        Notifications stop when that interface is released, so it must stay in
        self._microphone_interface for as long as the callback is registered.
        """
        if self._volume_callback:
            return
        volume = self.get_microphone_interface()
        if volume is None:
            logging.info("No input device, volume change callback not registered")
            return
        callback = _SharedVolumeCallback(self)
        try:
            volume.RegisterControlChangeNotify(callback)
        except Exception as e:
            logging.warning("Failed to register microphone volume change callback: %s", e)
            return
        self._volume_callback = callback

    def _unregister_volume_callback(self):
        if self._volume_callback and self._microphone_interface:
            try:
                self._microphone_interface.UnregisterControlChangeNotify(self._volume_callback)
            except Exception as e:
                logging.warning("Failed to unregister microphone volume change callback: %s", e)
        self._volume_callback = None

    def _on_volume_change(self):
        """Push volume updates to all widgets."""
        for widget in self._widgets[:]:
            try:
                widget.on_input_volume_changed()
            except:
                pass

    def _on_device_change(self):
        """Handle audio device add/remove/change."""
        self._invalidate_cache()
        self._unregister_volume_callback()
        self._microphone_interface = None

        if self._widgets:
            self._register_volume_callback()
            self._initialize_audio()

        for widget in self._widgets[:]:
            try:
                widget.on_input_device_changed()
            except:
                pass

    def get_microphone_interface(self) -> IAudioEndpointVolume | None:
        """Get volume control interface for microphone."""
        if self._microphone_interface is None:
            mic = self.get_microphone()
            if mic:
                try:
                    self._microphone_interface = mic.EndpointVolume
                except Exception as e:
                    logging.warning("Failed to get microphone interface: %s", e)
        return self._microphone_interface

    def get_microphone(self) -> AudioDevice | None:
        """Get default microphone device. Returns None if no mic available."""
        if self._cached_microphone is not None:
            return self._cached_microphone
        if self._microphone_checked:
            return None

        self._microphone_checked = True
        mic = self._get_microphone_device()
        if mic:
            self._cached_microphone = mic
        return mic

    def get_all_devices(self) -> list[tuple[str, str | None]]:
        """List all active microphone devices."""
        with self._cache_lock:
            if self._cached_devices is not None:
                return self._cached_devices
            generation = self._cache_generation

        try:
            result = _active_inputs()
            with self._cache_lock:
                if self._cache_generation == generation:
                    self._cached_devices = result
            return result
        except Exception:
            return []

    def get_default_device_id(self) -> str | None:
        """Return the ID of the current default microphone device."""
        try:
            enumerator = self._enumerator or AudioUtilities.GetDeviceEnumerator()
            default = enumerator.GetDefaultAudioEndpoint(EDataFlow.eCapture.value, _DEFAULT_ROLE.value)
            if default:
                return str(default.GetId())
        except Exception:
            pass
        return None

    def set_default_device(self, device_id: str) -> bool:
        """Switch default microphone."""
        try:
            AudioUtilities.SetDefaultDevice(device_id, roles=_DEFAULT_ROLES)
            return True
        except Exception as e:
            logging.error("Failed to set default microphone: %s", e)
            return False


class _SharedVolumeCallback(AudioEndpointVolumeCallback):
    """Forwards volume changes to the service."""

    def __init__(self, service: AudioInputService):
        super().__init__()
        self.service = service

    def on_notify(
        self, new_volume: float, new_mute: int, event_context: Any, channels: int, channel_volumes: list[float]
    ) -> None:
        self.service.volume_change_requested.emit()


class _SharedDeviceCallback(MMNotificationClient):
    """Forwards device changes to the service."""

    def __init__(self, service: AudioInputService):
        super().__init__()
        self.service = service
        self._state_lock = threading.Lock()
        self._last_device_id: str | None | _UnsetType = _UNSET
        self._last_state_changes: dict[str, int] = {}

    def on_default_device_changed(
        self, flow: str, flow_id: int, role: str, role_id: int, default_device_id: str | None
    ) -> None:
        """Handle default microphone device changes."""
        if flow_id != EDataFlow.eCapture.value or role_id != _DEFAULT_ROLE.value:
            return
        with self._state_lock:
            if default_device_id == self._last_device_id:
                return
            self._last_device_id = default_device_id
        self.service.device_change_requested.emit()

    def on_device_state_changed(self, device_id: str, new_state: str, new_state_id: int) -> None:
        """Handle device state changes (connected/disconnected)."""
        if new_state_id not in (
            DEVICE_STATE.ACTIVE.value,
            DEVICE_STATE.DISABLED.value,
            DEVICE_STATE.NOTPRESENT.value,
            DEVICE_STATE.UNPLUGGED.value,
        ):
            return
        with self._state_lock:
            if self._last_state_changes.get(device_id) == new_state_id:
                return
            self._last_state_changes[device_id] = new_state_id
            if new_state_id != DEVICE_STATE.ACTIVE.value and device_id == self._last_device_id:
                self._last_device_id = _UNSET
        self.service.device_change_requested.emit()

    def on_device_added(self, added_device_id: str) -> None:
        with self._state_lock:
            self._last_state_changes.pop(added_device_id, None)
        self.service.device_change_requested.emit()

    def on_device_removed(self, removed_device_id: str) -> None:
        with self._state_lock:
            self._last_state_changes.pop(removed_device_id, None)
            if removed_device_id == self._last_device_id:
                self._last_device_id = _UNSET
        self.service.device_change_requested.emit()
