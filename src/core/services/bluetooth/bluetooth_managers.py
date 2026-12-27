import asyncio
import contextlib
import logging
import threading
from collections.abc import Callable, Coroutine
from dataclasses import replace
from typing import Any, ClassVar

from PyQt6.QtCore import QCoreApplication, QObject, pyqtSignal
from winrt.runtime import ApartmentType, init_apartment, uninit_apartment
from winrt.windows.devices.bluetooth import BluetoothConnectionStatus

from core.services.bluetooth.bluetooth_api import (
    BluetoothNativeApi,
    bind_radio,
    close_adapter_watch,
    enrich_device,
    list_devices,
    open_adapter_watch,
    open_device_watch,
    radio_is_on,
    read_battery,
    set_radio_power,
)
from core.services.bluetooth.bluetooth_audio import (
    audio_is_connected,
    set_audio_connection,
)
from core.services.bluetooth.bluetooth_types import (
    BluetoothStatus,
    DeviceInfo,
    ScanResultStatus,
    format_address,
    profiles_from_cod,
)

logger = logging.getLogger("bluetooth_widget")

_RADIO_RETRY_DELAYS_S: tuple[float, ...] = (1.0, 2.0, 4.0)


def _connect_error(action: str, reason: str) -> str:
    if reason == "cancelled":
        return f"{action.capitalize()} cancelled"
    if reason in ("not_audio_device", "no_ks_controls"):
        return f"Failed to {action} device (no audio path; use Windows Settings)"
    if reason == "oneshot_failed":
        return f"Failed to {action} device (audio driver request failed)"
    if reason == "timeout" and action == "connect":
        return "Failed to connect device. Is it powered on and in range?"
    if reason == "timeout":
        return f"Failed to {action} device"
    return f"Failed to {action} device"


class BluetoothManager(QObject):
    """Runs on an asyncio loop in a thread of its own. Signals carry copies, never the devices the loop changes."""

    scan_started = pyqtSignal()
    scan_completed = pyqtSignal(object, object)  # ScanResultStatus, list[DeviceInfo]
    _scan_finished = pyqtSignal(object, object, bool, int)  # status, devices, has_more, scan_seq
    status_updated = pyqtSignal(object)  # BluetoothStatus
    refresh_failed = pyqtSignal(str)
    connection_finished = pyqtSignal(bool, str, object)
    _connection_finished = pyqtSignal(bool, str, object, object)  # success, message, device, connect (bool | None)
    _instance: ClassVar[BluetoothManager | None] = None
    _users: ClassVar[int] = 0
    _connect_address: str = ""
    _connect_target: bool = False
    _connect_gen: int = 0
    _scan_seq: int = 0
    _radio_gen: int = 0

    def __init__(self) -> None:
        super().__init__()
        self._loop = asyncio.new_event_loop()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._stopping = False
        self._native: BluetoothNativeApi | None = None
        try:
            self._native = BluetoothNativeApi()
        except RuntimeError:
            self._native = None
        self._pending_scan = False
        self._scan_seq = 0
        self._refresh_pending = False
        self._refresh_le_pending = False
        self._refresh_running = False
        self._scan_running = False
        self._connect_running = False
        self._connect_address = ""
        self._connect_target = False
        self._connect_gen = 0
        self._radio_running = False
        self._started = False
        self._radio_subscribed = False
        self._devices: dict[str, DeviceInfo] = {}
        self._le_cache: dict[str, DeviceInfo] = {}
        self._radio_on = False
        self._radio: Any | None = None
        self._radio_token: Any | None = None
        self._watches: dict[int, tuple[Any, Any]] = {}
        self._adapter_watch: Any | None = None
        self._adapter_gen = 0
        self._radio_gen = 0
        self._enum_lock: asyncio.Lock | None = None
        self._radio_op_lock: asyncio.Lock | None = None
        self._radio_state_lock = threading.Lock()
        self._radio_retry_count = 0
        self._radio_retry_handle: asyncio.TimerHandle | None = None
        self._connect_cancel = threading.Event()
        self._thread = threading.Thread(target=self._run, name="BluetoothManager", daemon=True)
        self._thread.start()
        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._quit)

    @classmethod
    def acquire(cls) -> BluetoothManager:
        if cls._instance is None:
            cls._instance = cls()
        cls._users += 1
        return cls._instance

    def release(self) -> None:
        type(self)._users = max(type(self)._users - 1, 0)
        if type(self)._users > 0:
            return
        if type(self)._instance is self:
            type(self)._instance = None
        app = QCoreApplication.instance()
        if app is not None:
            with contextlib.suppress(RuntimeError, TypeError):
                app.aboutToQuit.disconnect(self._quit)
        self._call(self._stop)

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        apartment_initialized = False
        try:
            init_apartment(ApartmentType.MULTI_THREADED)
            apartment_initialized = True
            self._loop.run_forever()
        except Exception:
            logger.exception("The Bluetooth thread stopped")
        finally:
            need_shutdown = False
            with self._radio_state_lock:
                if not self._stopping:
                    self._stopping = True
                    need_shutdown = True
            if need_shutdown:
                self.shutdown()
            try:
                self._loop.run_until_complete(self._cancel_tasks())
                self._loop.run_until_complete(self._loop.shutdown_default_executor())
                if self._tasks:
                    self._loop.run_until_complete(self._cancel_tasks())
            finally:
                self._loop.close()
                if apartment_initialized:
                    with contextlib.suppress(Exception):
                        uninit_apartment()

    def _stop(self) -> None:
        # The last widget's release and the app quitting both stop the loop, the second while it already winds down
        with self._radio_state_lock:
            if self._stopping:
                return
            self._stopping = True
        self.shutdown()
        self._loop.stop()

    def _quit(self) -> None:
        self._call(self._stop)
        self._thread.join(2)

    async def _cancel_tasks(self) -> None:
        while self._tasks:
            tasks = list(self._tasks)
            self._tasks.clear()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _call(self, callback: Callable[..., Any], *args: Any) -> None:
        """Runs callback on the Bluetooth thread; safe from any thread, and a no-op once the thread stopped."""
        with contextlib.suppress(RuntimeError):
            self._loop.call_soon_threadsafe(callback, *args)

    def _ensure_enum_lock(self) -> asyncio.Lock | None:
        if self._enum_lock is None:
            self._enum_lock = asyncio.Lock()
        return self._enum_lock

    def _ensure_radio_lock(self) -> asyncio.Lock:
        if self._radio_op_lock is None:
            self._radio_op_lock = asyncio.Lock()
        return self._radio_op_lock

    def _cancel_radio_retry(self) -> None:
        if self._radio_retry_handle is not None:
            self._radio_retry_handle.cancel()
            self._radio_retry_handle = None

    def _schedule_radio_retry(self) -> None:
        if not self._alive() or self._radio_retry_handle is not None:
            return
        if self._radio_retry_count >= len(_RADIO_RETRY_DELAYS_S):
            return
        delay = _RADIO_RETRY_DELAYS_S[self._radio_retry_count]
        self._radio_retry_count += 1

        def _fire() -> None:
            self._radio_retry_handle = None
            if self._alive():
                self._refresh_le_pending = True
                self._start_task(self._refresh_async())

        self._radio_retry_handle = self._loop.call_later(delay, _fire)

    @property
    def has_pending_scan(self) -> bool:
        return self._pending_scan

    def start(self) -> None:
        self._call(self._start)

    def _start(self) -> None:
        if self._stopping:
            return
        if self._started:
            self._emit_status()
            return
        self._ensure_enum_lock()
        self._started = True
        self._start_adapter_watch()
        self._refresh_le_pending = True
        self._schedule(self._refresh_async())

    def shutdown(self) -> None:
        self._started = False
        self._adapter_gen += 1
        self._cancel_radio_retry()
        self._radio_retry_count = 0
        self._connect_cancel.set()
        self._refresh_pending = False
        self._refresh_le_pending = False
        self._pending_scan = False
        self._scan_seq = 0
        with self._radio_state_lock:
            self._connect_running = False
            self._connect_address = ""
            self._connect_target = False
            self._radio_running = False
        self._stop_adapter_watch()
        self._clear_device_watchers()
        self._unsubscribe_radio()
        self._le_cache.clear()
        self._devices.clear()

    def refresh(self) -> None:
        self._refresh_le_pending = True
        self._schedule(self._refresh_async())

    @property
    def scan_seq(self) -> int:
        with self._radio_state_lock:
            return self._scan_seq

    def scan(self) -> None:
        with self._radio_state_lock:
            self._scan_seq += 1
        self._schedule(self._scan_async())

    def set_radio(self, on: bool) -> bool:
        with self._radio_state_lock:
            if self._stopping or self._connect_running or self._radio_running:
                return False
            self._radio_running = True
        if not self._schedule(self._set_radio_async(on)):
            with self._radio_state_lock:
                self._radio_running = False
            return False
        return True

    def connect_device(self, address: str) -> None:
        self._schedule(self._connect_async(address, True))

    def disconnect_device(self, address: str) -> None:
        self._schedule(self._connect_async(address, False))

    def _schedule(self, coro: Coroutine[Any, Any, Any]) -> bool:
        if self._stopping:
            coro.close()
            return False
        try:
            self._loop.call_soon_threadsafe(self._start_task, coro)
            return True
        except RuntimeError:
            coro.close()
            return False

    def _start_task(self, coro: Coroutine[Any, Any, Any]) -> None:
        if self._stopping:
            coro.close()
            return
        # The loop holds tasks weakly, a task nothing else holds can vanish halfway
        task = self._loop.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _safe_create_task(self, callback: Callable[..., Coroutine[Any, Any, Any]], *args: Any) -> None:
        if self._stopping or not self._started:
            return
        self._start_task(callback(*args))

    def _bridge(self, callback: Callable[..., Coroutine[Any, Any, Any]]) -> Callable[[Any, Any], None]:
        def wrapper(sender: Any, _args: Any) -> None:
            if self._started:
                self._call(self._safe_create_task, callback, sender)

        return wrapper

    def _bridge_plain(self, callback: Callable[..., Coroutine[Any, Any, Any]]) -> Callable[..., None]:
        def wrapper(*args: Any) -> None:
            if self._started:
                self._call(self._safe_create_task, callback, *args)

        return wrapper

    def _emit_status(self) -> None:
        devices = [replace(device) for device in self._devices.values()]
        self.status_updated.emit(BluetoothStatus(radio_on=self._radio_on, devices=devices))

    def _emit_scan_completed(
        self,
        status: ScanResultStatus,
        devices: list[DeviceInfo],
        scan_seq: int | None = None,
    ) -> None:
        with self._radio_state_lock:
            latest_seq = self._scan_seq
        emitted_seq = latest_seq if scan_seq is None else scan_seq
        has_more = self._pending_scan or emitted_seq < latest_seq
        self._scan_finished.emit(status, [replace(device) for device in devices], has_more, emitted_seq)
        self.scan_completed.emit(status, [replace(device) for device in devices])

    def _emit_connection_finished(
        self,
        success: bool,
        message: str,
        device: DeviceInfo,
        connect: bool | None = None,
    ) -> None:
        self._connection_finished.emit(success, message, replace(device), connect)
        self.connection_finished.emit(success, message, replace(device))

    def _set_connected(self, device: DeviceInfo, connected: bool) -> None:
        device.connected = connected
        device.profiles = profiles_from_cod(device.major_class, connected)
        if not connected:
            device.battery = None

    async def _read_battery(self, device: DeviceInfo) -> None:
        if not device.connected or not device.address_int:
            device.battery = None
            return
        gen = self._adapter_gen
        loop = asyncio.get_running_loop()
        battery = await loop.run_in_executor(None, read_battery, device.address_int)
        if not self._alive() or gen != self._adapter_gen or not device.connected:
            return
        device.battery = battery

    def _alive(self) -> bool:
        return self._started

    def _start_adapter_watch(self) -> None:
        if self._adapter_watch is not None:
            return
        self._adapter_watch = open_adapter_watch(self._bridge_plain(self._on_adapter_changed))

    def _stop_adapter_watch(self) -> None:
        close_adapter_watch(self._adapter_watch)
        self._adapter_watch = None

    def _reset_backend(self) -> None:
        """Clear radio and device state after a HW change."""
        self._adapter_gen += 1
        self._cancel_radio_retry()
        self._radio_retry_count = 0
        self._connect_cancel.set()
        self._unsubscribe_radio()
        self._clear_device_watchers()
        self._devices.clear()
        self._le_cache.clear()
        self._radio_on = False

    async def _on_adapter_changed(self, kind: str = "Updated") -> None:
        """Adapter events rebuild; DeviceAdded/Removed refresh the list."""
        if not self._alive():
            return
        if kind.startswith("Device"):
            self._refresh_le_pending = True
            busy = self._connect_running or self._scan_running or self._refresh_running
            if busy:
                self._refresh_pending = True
                return
            await self._refresh_async()
            return
        busy = self._connect_running or self._scan_running or self._refresh_running
        self._reset_backend()
        self._emit_status()
        self._refresh_le_pending = True
        if busy:
            self._refresh_pending = True
            return
        await self._refresh_async()

    async def _refresh_async(self) -> None:
        if not self._alive():
            return
        if self._scan_running or self._refresh_running or self._connect_running:
            self._refresh_pending = True
            return
        lock = self._ensure_enum_lock()
        if lock is None:
            return
        self._refresh_running = True
        refresh_le = self._refresh_le_pending or not self._le_cache
        self._refresh_le_pending = False
        gen = self._adapter_gen
        conn_gen = self._connect_gen
        radio_gen = self._radio_gen
        try:
            async with lock:
                gen = self._adapter_gen
                conn_gen = self._connect_gen
                radio_gen = self._radio_gen
                if not self._alive():
                    return
                if self._connect_running:
                    self._refresh_pending = True
                    return
                radio = await radio_is_on()
                if not self._alive() or gen != self._adapter_gen:
                    return
                if self._connect_running or conn_gen != self._connect_gen or radio_gen != self._radio_gen:
                    self._refresh_pending = True
                    return

                # WinRT Radio can lag after a dongle swap while devices still enumerate.
                # Only RadioState.OFF is treated as really off.
                if radio is False:
                    self._cancel_radio_retry()
                    self._radio_retry_count = 0
                    self._radio_on = False
                    self._devices.clear()
                    self._le_cache.clear()
                    self._clear_device_watchers()
                    if not self._radio_subscribed:
                        watch = await bind_radio(self._bridge(self._on_radio_state_changed))
                        if not self._alive() or gen != self._adapter_gen:
                            self._dispose_radio_watch(watch)
                            return
                        if radio_gen != self._radio_gen:
                            self._dispose_radio_watch(watch)
                            self._refresh_pending = True
                            return
                        if watch is not None:
                            self._unsubscribe_radio()
                            self._radio, self._radio_token = watch
                            self._radio_subscribed = True
                    self._emit_status()
                    return

                devices, le_cache = await list_devices(
                    self._native,
                    inquiry=False,
                    le_cache=self._le_cache,
                    refresh_le=refresh_le,
                )
                if not self._alive() or gen != self._adapter_gen:
                    return
                if self._connect_running or conn_gen != self._connect_gen or radio_gen != self._radio_gen:
                    self._refresh_pending = True
                    return
                self._le_cache = le_cache

                if radio is None and not devices:
                    self._radio_on = False
                    self._devices.clear()
                    self._le_cache.clear()
                    self._clear_device_watchers()
                    self._emit_status()
                    self._schedule_radio_retry()
                    return

                self._cancel_radio_retry()
                self._radio_retry_count = 0
                self._radio_on = True
                self._devices = {d.address: d for d in devices if d.address}
                if not self._radio_subscribed:
                    watch = await bind_radio(self._bridge(self._on_radio_state_changed))
                    if not self._alive() or gen != self._adapter_gen:
                        self._dispose_radio_watch(watch)
                        return
                    if radio_gen != self._radio_gen:
                        self._dispose_radio_watch(watch)
                        self._refresh_pending = True
                        return
                    if watch is not None:
                        self._unsubscribe_radio()
                        self._radio, self._radio_token = watch
                        self._radio_subscribed = True
                await self._sync_device_watchers(list(self._devices.values()), gen=gen, radio_gen=radio_gen)
                if not self._alive() or gen != self._adapter_gen:
                    return
                if radio_gen != self._radio_gen:
                    self._refresh_pending = True
                    return
                self._emit_status()
        except Exception as e:
            logger.error("Bluetooth refresh failed: %s", e)
            if self._alive() and gen == self._adapter_gen:
                self._emit_status()
                self.refresh_failed.emit(str(e) or "Bluetooth refresh failed")
        finally:
            self._refresh_running = False
            if self._alive() and not self._connect_running:
                if self._refresh_pending:
                    self._refresh_pending = False
                    self._schedule(self._refresh_async())
                elif self._pending_scan:
                    self._pending_scan = False
                    self._schedule(self._scan_async())

    async def _scan_async(self) -> None:
        if not self._alive():
            return
        if self._scan_running or self._refresh_running or self._connect_running:
            self._pending_scan = True
            self.scan_started.emit()
            return
        lock = self._ensure_enum_lock()
        if lock is None:
            return
        self._pending_scan = False
        self._scan_running = True
        self.scan_started.emit()
        gen = self._adapter_gen
        conn_gen = self._connect_gen
        radio_gen = self._radio_gen
        with self._radio_state_lock:
            scan_seq = self._scan_seq
        try:
            async with lock:
                gen = self._adapter_gen
                conn_gen = self._connect_gen
                radio_gen = self._radio_gen
                with self._radio_state_lock:
                    scan_seq = self._scan_seq
                if not self._alive():
                    return
                if self._connect_running:
                    self._pending_scan = True
                    return
                radio = await radio_is_on()
                if not self._alive():
                    return
                if gen != self._adapter_gen:
                    self._emit_scan_completed(ScanResultStatus.RADIO_OFF, [], scan_seq)
                    return
                if radio_gen != self._radio_gen:
                    self._refresh_pending = True
                    self._emit_scan_completed(ScanResultStatus.RADIO_OFF, [], scan_seq)
                    return
                if self._native is None:
                    self._emit_scan_completed(ScanResultStatus.API_UNAVAILABLE, [], scan_seq)
                    return
                if radio is not True:
                    self._radio_on = False
                    self._devices.clear()
                    self._le_cache.clear()
                    self._clear_device_watchers()
                    self._emit_status()
                    self._emit_scan_completed(ScanResultStatus.RADIO_OFF, [], scan_seq)
                    return
                devices, le_cache = await list_devices(
                    self._native,
                    inquiry=True,
                    le_cache=self._le_cache,
                    refresh_le=True,
                )
                if not self._alive():
                    return
                if gen != self._adapter_gen:
                    self._emit_scan_completed(ScanResultStatus.RADIO_OFF, [], scan_seq)
                    return
                if radio_gen != self._radio_gen:
                    self._refresh_pending = True
                    self._emit_scan_completed(ScanResultStatus.RADIO_OFF, [], scan_seq)
                    return
                self._le_cache = le_cache
                paired = [d for d in devices if d.paired or d.remembered]
                self._radio_on = True
                if self._connect_running or conn_gen != self._connect_gen:
                    self._refresh_pending = True
                    emitted_devices = [
                        self._devices[d.address] if (d.paired or d.remembered) and d.address in self._devices else d
                        for d in devices
                    ]
                    self._emit_scan_completed(ScanResultStatus.SUCCESS, emitted_devices, scan_seq)
                else:
                    self._devices = {d.address: d for d in paired if d.address}
                    await self._sync_device_watchers(paired, gen=gen, radio_gen=radio_gen)
                    if not self._alive():
                        return
                    if gen != self._adapter_gen:
                        self._emit_scan_completed(ScanResultStatus.RADIO_OFF, [], scan_seq)
                        return
                    if radio_gen != self._radio_gen:
                        self._refresh_pending = True
                        self._emit_scan_completed(ScanResultStatus.RADIO_OFF, [], scan_seq)
                        return
                    self._emit_status()
                    self._emit_scan_completed(ScanResultStatus.SUCCESS, devices, scan_seq)
        except Exception as e:
            logger.error("Bluetooth scan failed: %s", e)
            if self._alive():
                status = ScanResultStatus.ERROR if gen == self._adapter_gen else ScanResultStatus.RADIO_OFF
                self._emit_scan_completed(status, [], scan_seq)
        finally:
            self._scan_running = False
            if self._alive() and not self._connect_running:
                if self._pending_scan:
                    self._pending_scan = False
                    self._schedule(self._scan_async())
                elif self._refresh_pending:
                    self._refresh_pending = False
                    self._schedule(self._refresh_async())

    async def _set_radio_async(self, on: bool) -> None:
        lock = self._ensure_radio_lock()
        async with lock:
            with self._radio_state_lock:
                if not self._alive():
                    self._radio_running = False
                    return
                if self._connect_running:
                    self._radio_running = False
                    connect_active = True
                else:
                    self._radio_running = True
                    connect_active = False
            if connect_active:
                self._emit_status()
                self.refresh_failed.emit("Unable to change Bluetooth power")
                return
            try:
                ok = await set_radio_power(on)
                if not self._alive():
                    return
                if not ok:
                    radio = await radio_is_on()
                    if not self._alive():
                        return
                    self._radio_on = bool(radio)
                    if not self._radio_on:
                        self._devices.clear()
                        self._le_cache.clear()
                        self._clear_device_watchers()
                    self._emit_status()
                    self.refresh_failed.emit("Unable to change Bluetooth power")
                    return
                self._radio_gen += 1
                if not on:
                    self._radio_on = False
                    self._devices.clear()
                    self._le_cache.clear()
                    self._clear_device_watchers()
                    self._emit_status()
                self._refresh_le_pending = True
                await self._refresh_async()
            finally:
                with self._radio_state_lock:
                    self._radio_running = False

    async def _connect_async(self, address: str, connect: bool) -> None:
        if not self._alive():
            return
        action = "connect" if connect else "disconnect"
        device = self._devices.get(address)
        if device is None:
            self._emit_connection_finished(False, "Device not found", DeviceInfo(name="", address=address), connect)
            return

        busy_error: str | None = None
        coalesced = False
        with self._radio_state_lock:
            if not self._alive():
                return
            if self._connect_running:
                if self._connect_address == address and self._connect_target == connect:
                    coalesced = True
                else:
                    busy_error = "Another connection is in progress"
            elif self._radio_running:
                busy_error = "Bluetooth power change is in progress"
            elif device.supports_connect:
                self._connect_running = True
                self._connect_address = address
                self._connect_target = connect
                self._connect_gen += 1
                self._connect_cancel.clear()

        if coalesced:
            return
        if busy_error is not None:
            self._emit_connection_finished(False, busy_error, device, connect)
            return
        if not device.supports_connect:
            self._emit_connection_finished(False, "Use Windows Settings to manage this device", device, connect)
            return

        gen = self._adapter_gen
        finished = False
        try:
            loop = asyncio.get_running_loop()
            addr = device.address_int or device.address
            name = device.name or ""
            cancel = self._connect_cancel
            audio_before = await loop.run_in_executor(None, audio_is_connected, name)
            if not self._alive():
                return
            if gen != self._adapter_gen:
                finished = True
                self._finish_connect(device, False, _connect_error(action, "cancelled"))
                return
            error = await loop.run_in_executor(
                None,
                lambda: set_audio_connection(addr, connect=connect, device_name=name, cancel=cancel),
            )
            if not self._alive():
                return
            if gen != self._adapter_gen:
                finished = True
                self._finish_connect(device, False, _connect_error(action, "cancelled"))
                return
            audio = await loop.run_in_executor(None, audio_is_connected, name)
            if not self._alive():
                return
            if gen != self._adapter_gen:
                finished = True
                self._finish_connect(device, False, _connect_error(action, "cancelled"))
                return
            if error is None and audio != connect:
                error = "timeout"
            live = self._devices.get(address) or device
            # Idle audio + WinRT still Connected is not a real disconnect.
            if error is None and not connect and audio_before is not True:
                await enrich_device(live)
                if not self._alive():
                    return
                if gen != self._adapter_gen:
                    finished = True
                    self._finish_connect(live, False, _connect_error(action, "cancelled"))
                    return
                if live.connected:
                    error = "timeout"
                live = self._devices.get(address) or live
            if error is not None:
                finished = True
                self._finish_connect(live, False, _connect_error(action, error))
                return
            if audio is not None:
                self._set_connected(live, audio)
                if live.connected:
                    await self._read_battery(live)
                    if not self._alive():
                        return
                    if gen != self._adapter_gen:
                        finished = True
                        self._finish_connect(live, False, _connect_error(action, "cancelled"))
                        return
                    current = self._devices.get(address)
                    if current is not None and current is not live:
                        self._set_connected(current, live.connected)
                        current.battery = live.battery
                        live = current
            finished = True
            self._finish_connect(live, True, f"Device {action}ed")
        except Exception as e:
            if self._alive():
                finished = True
                self._finish_connect(self._devices.get(address) or device, False, str(e))
        finally:
            if not finished:
                with self._radio_state_lock:
                    self._connect_running = False
                    self._connect_address = ""
                    self._connect_target = False

    def _finish_connect(
        self,
        device: DeviceInfo,
        success: bool,
        message: str,
        connect: bool | None = None,
    ) -> None:
        with self._radio_state_lock:
            target = self._connect_target if connect is None else connect
            self._connect_running = False
            self._connect_address = ""
            self._connect_target = False
        self._emit_connection_finished(success, message, device, target)
        self._emit_status()
        if self._alive() and not self._refresh_running and not self._scan_running:
            if self._refresh_pending:
                self._refresh_pending = False
                self._schedule(self._refresh_async())
            elif self._pending_scan:
                self._pending_scan = False
                self._schedule(self._scan_async())

    async def _on_radio_state_changed(self, _sender: Any) -> None:
        if not self._alive():
            return
        busy = self._connect_running or self._scan_running or self._refresh_running
        self._refresh_le_pending = True
        if busy:
            self._refresh_pending = True
            return
        await self._refresh_async()

    async def _on_device_connection_changed(self, sender: Any) -> None:
        if not self._alive():
            return
        if self._connect_running:
            self._refresh_pending = True
            return
        gen = self._adapter_gen
        try:
            address_int = int(sender.bluetooth_address)
            connected = int(sender.connection_status) == int(BluetoothConnectionStatus.CONNECTED)
        except Exception:
            self._refresh_le_pending = True
            if not (self._scan_running or self._refresh_running):
                await self._refresh_async()
            else:
                self._refresh_pending = True
            return

        device = self._devices.get(format_address(address_int))
        if device is None:
            self._refresh_le_pending = True
            if not (self._scan_running or self._refresh_running):
                await self._refresh_async()
            else:
                self._refresh_pending = True
            return

        if device.connected == connected:
            if connected and device.battery is None:
                await self._read_battery(device)
                if self._alive() and gen == self._adapter_gen:
                    self._emit_status()
            return
        self._set_connected(device, connected)
        if connected:
            await self._read_battery(device)
        if self._alive() and gen == self._adapter_gen:
            self._emit_status()

    async def _sync_device_watchers(
        self,
        devices: list[DeviceInfo],
        gen: int | None = None,
        radio_gen: int | None = None,
    ) -> None:
        """Add/remove watchers by MAC - do not tear down unchanged devices."""
        if (
            not self._alive()
            or (gen is not None and gen != self._adapter_gen)
            or (radio_gen is not None and radio_gen != self._radio_gen)
        ):
            return
        needed = {d.address_int: d for d in devices if d.address_int}
        for address in list(self._watches):
            if address not in needed:
                self._unwatch_device(address)
        on_changed = self._bridge(self._on_device_connection_changed)
        for address, device in needed.items():
            if (
                not self._alive()
                or (gen is not None and gen != self._adapter_gen)
                or (radio_gen is not None and radio_gen != self._radio_gen)
            ):
                return
            if address in self._watches:
                continue
            watch = await open_device_watch(device, on_changed)
            if (
                not self._alive()
                or (gen is not None and gen != self._adapter_gen)
                or (radio_gen is not None and radio_gen != self._radio_gen)
            ):
                self._dispose_device_watch(watch, address)
                return
            if watch is not None:
                if address in self._watches:
                    self._dispose_device_watch(watch, address)
                else:
                    self._watches[address] = watch

    @staticmethod
    def _dispose_radio_watch(watch: tuple[Any, Any] | None) -> None:
        if watch is None:
            return
        radio, token = watch
        try:
            radio.remove_state_changed(token)
        except Exception as e:
            logger.warning("Bluetooth radio unsubscribe failed: %s", e)

    @staticmethod
    def _dispose_device_watch(watch: tuple[Any, Any] | None, address: int | str = "") -> None:
        if watch is None:
            return
        bt, token = watch
        try:
            bt.remove_connection_status_changed(token)
        except Exception as e:
            logger.warning("Bluetooth device unwatch failed for %s: %s", address, e)
        try:
            close = getattr(bt, "close", None)
            if callable(close):
                close()
        except Exception as e:
            logger.warning("Bluetooth device close failed for %s: %s", address, e)

    def _unsubscribe_radio(self) -> None:
        if self._radio is not None and self._radio_token is not None:
            self._dispose_radio_watch((self._radio, self._radio_token))
        self._radio = None
        self._radio_token = None
        self._radio_subscribed = False

    def _unwatch_device(self, address: int) -> None:
        watch = self._watches.pop(address, None)
        if watch is None:
            return
        self._dispose_device_watch(watch, address)

    def _clear_device_watchers(self) -> None:
        for address in list(self._watches):
            self._unwatch_device(address)
