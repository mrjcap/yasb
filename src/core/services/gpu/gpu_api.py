import ctypes
import logging
import math
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import suppress
from ctypes import Array, COMError, byref, c_byte, c_char, wintypes
from typing import ClassVar, NamedTuple, NotRequired, TypedDict, cast

from PyQt6.QtCore import QCoreApplication, QObject, QThread, pyqtSignal, pyqtSlot

from core.utils.win32.bindings.adl import (
    ADL_MAIN_MALLOC_CALLBACK,
    ADLAdapterInfo,
    ADLFanSpeedValue,
    AdlLibrary,
    ADLODNFanControl,
    ADLTemperature,
)
from core.utils.win32.bindings.dxgi import CreateDXGIFactory1
from core.utils.win32.bindings.nvml import NVML_TEMPERATURE_GPU, NvmlLibrary, nvmlMemory_t
from core.utils.win32.bindings.pdh import pdh
from core.utils.win32.constants import PDH_FMT_DOUBLE
from core.utils.win32.structs import PDH_FMT_COUNTERVALUE_ITEM_W

logger = logging.getLogger("gpu_widget")

_VENDOR_NVIDIA = 0x10DE
_VENDOR_AMD = 0x1002
_VENDOR_WARP = 0x1414
_PDH_MORE_DATA = 0x800007D2


class GpuData(NamedTuple):
    gpu_index: int
    name: str
    utilization: float
    mem_total: int
    mem_used: int
    mem_free: int
    mem_shared_total: int
    mem_shared_used: int
    temp: int
    fan_speed: int
    power_draw: float


class _DxgiGpu(TypedDict):
    name: str
    vram_total: int
    shared_total: int
    luid_str: str
    vendor_id: int


class _LuidInfo(TypedDict):
    index: int
    name: str
    vram_total: int
    shared_total: int
    nvml_handle: NotRequired[ctypes.c_void_p]
    adl_index: NotRequired[int]


def _luid_str(name: str) -> str:
    idx = name.lower().find("luid_0x")
    if idx == -1:
        return name
    parts = name[idx:].split("_")
    return ("_".join(parts[:3]) if len(parts) >= 3 else name).lower()


def _read_dxgi_gpus() -> list[_DxgiGpu]:
    """Enumerate physical GPU adapters via DXGI. Skips Microsoft WARP software adapter."""
    result: list[_DxgiGpu] = []
    factory = CreateDXGIFactory1()
    if factory is None:
        logger.warning("DXGI enumeration failed: CreateDXGIFactory1")
        return result
    index = 0
    while True:
        try:
            adapter = factory.EnumAdapters(index)
        except COMError:
            break
        if not adapter:
            break
        index += 1
        try:
            desc = adapter.GetDesc()
        except COMError:
            continue
        if desc.VendorId == _VENDOR_WARP:
            continue
        high = desc.AdapterLuid.HighPart & 0xFFFFFFFF
        result.append(
            {
                "name": desc.Description.strip(),
                "vram_total": desc.DedicatedVideoMemory,
                "shared_total": desc.SharedSystemMemory,
                "luid_str": f"luid_0x{high:08x}_0x{desc.AdapterLuid.LowPart:08x}",
                "vendor_id": desc.VendorId,
            }
        )
    return result


class _NvmlState:
    def __init__(self) -> None:
        self.dll: NvmlLibrary | None = None
        self.name_map: dict[str, list[ctypes.c_void_p]] = {}

    def load(self) -> None:
        try:
            dll = NvmlLibrary()
            if dll.nvmlInit_v2() != 0:
                return
        except OSError:
            return

        self.dll = dll
        try:
            count = ctypes.c_uint()
            if dll.nvmlDeviceGetCount_v2(byref(count)) != 0:
                return
            for i in range(count.value):
                handle = ctypes.c_void_p()
                if dll.nvmlDeviceGetHandleByIndex_v2(i, byref(handle)) != 0:
                    continue
                buf = ctypes.create_string_buffer(96)
                if dll.nvmlDeviceGetName(handle, buf, 96) == 0:
                    name = buf.value.decode("utf-8", "replace")
                    self.name_map.setdefault(name, []).append(handle)
        except Exception:
            self.shutdown()

    def get_mem_total(self, handle: ctypes.c_void_p) -> int:
        if self.dll is None:
            return 0
        mem = nvmlMemory_t()
        return mem.total if self.dll.nvmlDeviceGetMemoryInfo(handle, byref(mem)) == 0 else 0

    def query(self, handle: ctypes.c_void_p) -> tuple[int, int, float]:
        """Returns (temp_c, fan_pct, power_w)."""
        if self.dll is None:
            return 0, 0, 0.0
        temp, fan, power = ctypes.c_uint(), ctypes.c_uint(), ctypes.c_uint()
        t = self.dll.nvmlDeviceGetTemperature(handle, NVML_TEMPERATURE_GPU, byref(temp))
        f = self.dll.nvmlDeviceGetFanSpeed(handle, byref(fan))
        p = self.dll.nvmlDeviceGetPowerUsage(handle, byref(power))
        return (
            temp.value if t == 0 else 0,
            fan.value if f == 0 else 0,
            power.value / 1000.0 if p == 0 else 0.0,
        )

    def shutdown(self) -> None:
        if self.dll is not None:
            try:
                self.dll.nvmlShutdown()
            except Exception:
                pass
            self.dll = None
        self.name_map.clear()


class _AdlState:
    """OverdriveN first (modern GPUs), Overdrive5 fallback (older GPUs)."""

    def __init__(self) -> None:
        self.dll: AdlLibrary | None = None
        self.ctx = ctypes.c_void_p()
        self.active_indices: list[int] = []
        self._odn_temp = False
        self._odn_fan = False
        self._od5_temp = False
        self._od5_fan = False
        self._malloc_blocks: dict[int, Array[c_char]] = {}
        self._malloc_cb = ADL_MAIN_MALLOC_CALLBACK(self._malloc)

    def _malloc(self, size: int) -> int:
        """Allocation callback handed to ADL2_Main_Control_Create.

        ADL keeps what this returns until the application frees it, so the block
        has to outlive the callback. Returning the address of a local buffer
        gives ADL memory that Python reclaims at the next collection, so keep a
        reference until shutdown.
        """
        buf = ctypes.create_string_buffer(size)
        addr = ctypes.addressof(buf)
        self._malloc_blocks[addr] = buf
        return addr

    @staticmethod
    def _resolve_adl_export(
        dll: AdlLibrary,
        name: str,
        argtypes: list[object],
        restype: object,
    ) -> Callable[..., int] | None:
        fn = getattr(dll, name, None)
        if callable(fn):
            return cast(Callable[..., int], fn)
        raw_dll = getattr(dll, "_dll", None)
        if raw_dll is None:
            return None
        try:
            raw_fn = getattr(raw_dll, name)
        except AttributeError:
            return None
        raw_fn.argtypes = argtypes
        raw_fn.restype = restype
        return cast(Callable[..., int], raw_fn)

    def _collect_physical_active_indices(self, dll: AdlLibrary, ctx: ctypes.c_void_p, count: int) -> list[int]:
        """Collect one active ADL adapter index per physical GPU."""
        pci_by_adapter: dict[int, tuple[int, int, int]] = {}
        info_fn = self._resolve_adl_export(
            dll,
            "ADL2_Adapter_AdapterInfo_Get",
            [ctypes.c_void_p, ctypes.POINTER(ADLAdapterInfo), ctypes.c_int],
            ctypes.c_int,
        )
        if info_fn is not None:
            infos = (ADLAdapterInfo * count)()
            if info_fn(ctx, infos, ctypes.sizeof(infos)) == 0:
                for k in range(count):
                    item = infos[k]
                    pci_by_adapter[item.iAdapterIndex] = (
                        item.iBusNumber,
                        item.iDeviceNumber,
                        item.iFunctionNumber,
                    )

        id_fn = (
            None
            if pci_by_adapter
            else self._resolve_adl_export(
                dll,
                "ADL2_Adapter_ID_Get",
                [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_int)],
                ctypes.c_int,
            )
        )

        active_indices: list[int] = []
        seen_pci: set[tuple[int, int, int]] = set()
        seen_ids: set[int] = set()
        for i in range(count):
            active = ctypes.c_int()
            if dll.ADL2_Adapter_Active_Get(ctx, i, byref(active)) != 0 or not active.value:
                continue
            if i in pci_by_adapter:
                pci_key = pci_by_adapter[i]
                if pci_key in seen_pci:
                    continue
                seen_pci.add(pci_key)
            elif id_fn is not None:
                adapter_id = ctypes.c_int()
                if id_fn(ctx, i, byref(adapter_id)) == 0:
                    if adapter_id.value in seen_ids:
                        continue
                    seen_ids.add(adapter_id.value)
            active_indices.append(i)
        return active_indices

    def load(self) -> None:
        try:
            dll = AdlLibrary()
        except OSError:
            return

        self._odn_temp = dll.has_overdrive_n_temperature
        self._odn_fan = dll.has_overdrive_n_fan_control
        self._od5_temp = dll.has_overdrive5_temperature
        self._od5_fan = dll.has_overdrive5_fan_speed

        ctx = ctypes.c_void_p()
        try:
            if dll.ADL2_Main_Control_Create(self._malloc_cb, 1, byref(ctx)) != 0 or not ctx:
                self._malloc_blocks.clear()
                return
        except Exception:
            self._malloc_blocks.clear()
            return

        self.dll = dll
        self.ctx = ctx
        try:
            count = ctypes.c_int()
            if dll.ADL2_Adapter_NumberOfAdapters_Get(ctx, byref(count)) != 0 or count.value <= 0:
                return
            self.active_indices = self._collect_physical_active_indices(dll, ctx, count.value)
        except Exception:
            self.shutdown()

    def query(self, adapter_index: int) -> tuple[int, int]:
        """Returns (temp_c, fan_pct)."""
        if self.dll is None:
            return 0, 0

        temp = 0
        if self._odn_temp:
            t_val = ctypes.c_int()
            if self.dll.ADL2_OverdriveN_Temperature_Get(self.ctx, adapter_index, 1, byref(t_val)) == 0 and t_val.value:
                temp = t_val.value // 1000
        if not temp and self._od5_temp:
            temp_s = ADLTemperature(iSize=ctypes.sizeof(ADLTemperature))
            if self.dll.ADL2_Overdrive5_Temperature_Get(self.ctx, adapter_index, 0, byref(temp_s)) == 0:
                temp = temp_s.iTemperature // 1000

        fan = 0
        if self._odn_fan:
            fan_ctl = ADLODNFanControl()
            if self.dll.ADL2_OverdriveN_FanControl_Get(self.ctx, adapter_index, byref(fan_ctl)) == 0:
                fan = fan_ctl.iCurrentFanSpeed
        if not fan and self._od5_fan:
            fan_s = ADLFanSpeedValue(iSize=ctypes.sizeof(ADLFanSpeedValue), iSpeedType=1)
            if self.dll.ADL2_Overdrive5_FanSpeed_Get(self.ctx, adapter_index, 0, byref(fan_s)) == 0:
                fan = fan_s.iFanSpeed

        return temp, fan

    def shutdown(self) -> None:
        if self.dll is not None and self.ctx:
            try:
                self.dll.ADL2_Main_Control_Destroy(self.ctx)
            except Exception:
                pass
        self.dll = None
        self.ctx = ctypes.c_void_p()
        self.active_indices.clear()
        # Safe only now that ADL has torn down and cannot touch them again.
        self._malloc_blocks.clear()


class GpuApi:
    def __init__(self, gpu_indices: Iterable[int]) -> None:
        self._gpu_indices: frozenset[int] = frozenset(gpu_indices)
        self._luid_info: dict[str, _LuidInfo] = {}
        self._dxgi_gpus: list[_DxgiGpu] = []
        self._ready = False
        self._pdh_bufs: dict[int, Array[c_byte]] = {}

        self._nvml = _NvmlState()
        self._adl = _AdlState()

        self._query: wintypes.HANDLE | None = None
        self._h_util: wintypes.HANDLE | None = None
        self._h_mem_ded: wintypes.HANDLE | None = None
        self._h_mem_shr: wintypes.HANDLE | None = None

        query = wintypes.HANDLE()
        if pdh.PdhOpenQueryW(None, None, byref(query)) != 0:
            logger.error("GpuApi: PdhOpenQueryW failed")
            return
        self._query = query

        h_util = wintypes.HANDLE()
        if pdh.PdhAddEnglishCounterW(self._query, r"\GPU Engine(*)\Utilization Percentage", None, byref(h_util)) == 0:
            self._h_util = h_util
        h_mem_ded = wintypes.HANDLE()
        if (
            pdh.PdhAddEnglishCounterW(self._query, r"\GPU Adapter Memory(*)\Dedicated Usage", None, byref(h_mem_ded))
            == 0
        ):
            self._h_mem_ded = h_mem_ded
        h_mem_shr = wintypes.HANDLE()
        if pdh.PdhAddEnglishCounterW(self._query, r"\GPU Adapter Memory(*)\Shared Usage", None, byref(h_mem_shr)) == 0:
            self._h_mem_shr = h_mem_shr

    def prime(self) -> None:
        """Seed PDH baseline, enumerate DXGI adapters, load vendor sensor libs."""
        if not self._query:
            return
        pdh.PdhCollectQueryData(self._query)
        util_rows = self._pdh_read_array(self._h_util)
        mem_rows = self._pdh_read_array(self._h_mem_ded)
        all_luids = sorted({_luid_str(n) for n, _ in util_rows + mem_rows})

        self._dxgi_gpus = _read_dxgi_gpus()
        self._luid_info = self._build_luid_info(all_luids)

        needed_vendors: set[int] = set()
        for g in self._dxgi_gpus:
            info = self._luid_info.get(g["luid_str"])
            if info and info["index"] in self._gpu_indices:
                needed_vendors.add(g["vendor_id"])

        if _VENDOR_NVIDIA in needed_vendors:
            self._nvml.load()
            self._bind_nvml()
        if _VENDOR_AMD in needed_vendors:
            self._adl.load()
            self._bind_adl()

        self._ready = True

    def collect(self) -> list[GpuData]:
        """Collect current GPU data."""
        if not self._ready or not self._query:
            return []

        pdh.PdhCollectQueryData(self._query)

        # Match Task Manager: sum each engine across processes, then take the busiest engine.
        eng_sum: dict[str, float] = {}
        for name, val in self._pdh_read_array(self._h_util):
            eng = name[name.lower().find("luid_") :].lower()
            eng_sum[eng] = eng_sum.get(eng, 0.0) + val

        util: dict[str, float] = {}
        for eng, val in eng_sum.items():
            luid = _luid_str(eng)
            util[luid] = min(100.0, max(util.get(luid, 0.0), val))

        mem_ded: dict[str, int] = {_luid_str(n): int(v) for n, v in self._pdh_read_array(self._h_mem_ded)}
        mem_shr: dict[str, int] = {_luid_str(n): int(v) for n, v in self._pdh_read_array(self._h_mem_shr)}

        result: list[GpuData] = []
        for luid, info in sorted(self._luid_info.items(), key=lambda x: x[1]["index"]):
            if info["index"] not in self._gpu_indices:
                continue

            total = info["vram_total"]
            used = mem_ded.get(luid, 0)
            temp, fan_speed, power_draw = 0, 0, 0.0

            nvml_handle = info.get("nvml_handle")
            adl_index = info.get("adl_index", -1)
            if nvml_handle is not None:
                temp, fan_speed, power_draw = self._nvml.query(nvml_handle)
            elif adl_index >= 0:
                temp, fan_speed = self._adl.query(adl_index)

            result.append(
                GpuData(
                    gpu_index=info["index"],
                    name=info["name"],
                    utilization=round(util.get(luid, 0.0), 1),
                    mem_total=total,
                    mem_used=used,
                    mem_free=max(0, total - used),
                    mem_shared_total=info["shared_total"],
                    mem_shared_used=mem_shr.get(luid, 0),
                    temp=temp,
                    fan_speed=fan_speed,
                    power_draw=power_draw,
                )
            )
        return result

    def available_indices(self) -> set[int]:
        return {info["index"] for info in self._luid_info.values()}

    def close(self) -> None:
        if self._query:
            try:
                pdh.PdhCloseQuery(self._query)
            except Exception:
                pass
        self._query = None
        self._h_util = None
        self._h_mem_ded = None
        self._h_mem_shr = None
        self._nvml.shutdown()
        self._adl.shutdown()
        self._pdh_bufs.clear()
        self._ready = False

    def _pdh_read_array(self, counter: wintypes.HANDLE | None) -> list[tuple[str, float]]:
        """Read a PDH formatted counter array, reusing buffers and retrying once on PDH_MORE_DATA."""
        if not counter:
            return []
        buf_size = wintypes.DWORD(0)
        count = wintypes.DWORD(0)
        pdh.PdhGetFormattedCounterArrayW(counter, PDH_FMT_DOUBLE, byref(buf_size), byref(count), None)
        if not count.value or not buf_size.value:
            return []
        key = counter.value or 0
        status = -1
        for _ in range(2):
            needed = buf_size.value
            if not needed:
                return []
            buf = self._pdh_bufs.get(key)
            if buf is None or ctypes.sizeof(buf) < needed:
                buf = (ctypes.c_byte * needed)()
                self._pdh_bufs[key] = buf
            buf_size.value = ctypes.sizeof(buf)
            status = pdh.PdhGetFormattedCounterArrayW(counter, PDH_FMT_DOUBLE, byref(buf_size), byref(count), buf)
            if status == 0:
                break
            if (status & 0xFFFFFFFF) != _PDH_MORE_DATA:
                return []
        if status != 0:
            return []
        buf = self._pdh_bufs[key]
        items = ctypes.cast(buf, ctypes.POINTER(PDH_FMT_COUNTERVALUE_ITEM_W))
        result: list[tuple[str, float]] = []
        for i in range(count.value):
            fmt = items[i].FmtValue
            if fmt.CStatus != 0:
                continue
            val = fmt.doubleValue
            if not math.isfinite(val):
                continue
            result.append((items[i].szName or "", max(0.0, val)))
        return result

    def _build_luid_info(self, all_luids: list[str]) -> dict[str, _LuidInfo]:
        """Map PDH LUIDs to DXGI adapter info. Index follows DXGI order.
        Only includes LUIDs that have a matching DXGI adapter."""
        luid_to_dxgi = {g["luid_str"]: g for g in self._dxgi_gpus}
        all_luid_set = set(all_luids)
        dxgi_ordered = [g["luid_str"] for g in self._dxgi_gpus if g["luid_str"] in all_luid_set]

        result: dict[str, _LuidInfo] = {}
        for i, luid in enumerate(dxgi_ordered):
            dg = luid_to_dxgi[luid]
            result[luid] = {
                "index": i,
                "name": dg["name"],
                "vram_total": dg["vram_total"],
                "shared_total": dg["shared_total"],
            }
        return result

    def _bind_nvml(self) -> None:
        """Bind NVML handles to luid_info entries for NVIDIA GPUs."""
        consumed: dict[str, int] = {}
        for luid, info in sorted(self._luid_info.items(), key=lambda x: x[1]["index"]):
            dg = next((g for g in self._dxgi_gpus if g["luid_str"] == luid), None)
            if dg and dg["vendor_id"] == _VENDOR_NVIDIA:
                handles = self._nvml.name_map.get(dg["name"])
                if handles:
                    pos = consumed.get(dg["name"], 0)
                    if pos < len(handles):
                        handle = handles[pos]
                        consumed[dg["name"]] = pos + 1
                        info["nvml_handle"] = handle
                        vram = self._nvml.get_mem_total(handle)
                        if vram:
                            info["vram_total"] = vram

    def _bind_adl(self) -> None:
        """Bind ADL adapter indices to luid_info entries for AMD GPUs."""
        amd_luids = [
            luid
            for luid, _ in sorted(self._luid_info.items(), key=lambda x: x[1]["index"])
            if any(g["luid_str"] == luid and g["vendor_id"] == _VENDOR_AMD for g in self._dxgi_gpus)
        ]
        for luid, adl_idx in zip(amd_luids, self._adl.active_indices):
            self._luid_info[luid]["adl_index"] = adl_idx


class GpuWorker(QThread):
    _class_lock: ClassVar[threading.Lock] = threading.Lock()
    _instance: ClassVar[GpuWorker | None] = None
    _quitting: ClassVar[bool] = False
    _retiring: ClassVar[set[GpuWorker]] = set()
    data_ready = pyqtSignal(list)

    @classmethod
    def is_quitting(cls) -> bool:
        return cls._quitting or QCoreApplication.closingDown()

    @classmethod
    def get_instance(cls, update_interval: int) -> GpuWorker | None:
        with cls._class_lock:
            if cls.is_quitting():
                return None
            if cls._instance is None:
                cls._instance = cls(update_interval)
            with cls._instance._lock:
                cls._instance._users += 1
            return cls._instance

    def release_user(self) -> None:
        """Decrement the caller reference count without stopping an idle reusable singleton."""
        with self._lock:
            if self._users > 0:
                self._users -= 1

    def release(self) -> None:
        """Decrement the reference count and stop the worker when no users or watchers remain."""
        cls = type(self)
        should_stop = False
        running = False
        with cls._class_lock:
            with self._lock:
                if self._users > 0:
                    self._users -= 1
                if self._users == 0 and not self._has_active_watchers_locked():
                    should_stop = True
                    self._stop_event.set()
                    self._released = True
                    self._wake_event.set()
                    running = self.isRunning()
            if should_stop:
                if cls._instance is self:
                    cls._instance = None
                if running:
                    cls._retiring.add(self)
        if should_stop:
            self._finish_stop(running)

    def __init__(self, update_interval: int, parent: QObject | None = None):
        super().__init__(parent)
        self._lock = threading.Lock()
        self._users = 0
        self.last: list[GpuData] | None = None
        self._update_interval = update_interval
        self._subscribers: dict[int, tuple[int, int]] = {}
        self._subscribers_managed = False
        self._manual_indices: set[int] = set()
        self._force_poll = False
        self._restart_if_active = False
        self._released = False
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._reload_event = threading.Event()
        self.finished.connect(self._on_thread_finished)
        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._on_about_to_quit)

    def _effective_indices_locked(self) -> frozenset[int]:
        indices = {gpu_idx for gpu_idx, _ in self._subscribers.values()}
        indices.update(self._manual_indices)
        return frozenset(indices)

    def _effective_interval_locked(self) -> int:
        if self._subscribers:
            return min(interval for _, interval in self._subscribers.values())
        return self._update_interval

    def _has_active_watchers_locked(self) -> bool:
        if not self._subscribers_managed:
            return bool(self._manual_indices)
        return bool(self._subscribers) or bool(self._manual_indices)

    def subscribe(self, subscriber_id: int, gpu_index: int, update_interval: int) -> None:
        """Register or update a GPU monitor subscriber without blocking the GUI thread."""
        with self._lock:
            if self._released or type(self).is_quitting():
                return
            old_indices = self._effective_indices_locked()
            is_new = subscriber_id not in self._subscribers
            self._subscribers_managed = True
            self._subscribers[subscriber_id] = (gpu_index, update_interval)
            self._update_interval = self._effective_interval_locked()
            new_indices = self._effective_indices_locked()
            if new_indices != old_indices:
                self._reload_event.set()
                self._restart_if_active = True
            if not self.isRunning():
                self._stop_event.clear()
                self._wake_event.clear()
                self._force_poll = False
                self._restart_if_active = False
                self.start()
            else:
                if is_new:
                    self._force_poll = True
                    self._restart_if_active = True
                self._wake_event.set()

    def unsubscribe(self, subscriber_id: int) -> None:
        """Remove a subscriber; re-prime if watched GPUs shrank or stop when none remain."""
        should_wait = False
        with self._lock:
            old_indices = self._effective_indices_locked()
            self._subscribers.pop(subscriber_id, None)
            if self._subscribers:
                self._update_interval = self._effective_interval_locked()
            new_indices = self._effective_indices_locked()
            if new_indices != old_indices and new_indices:
                self._reload_event.set()
            elif not self._has_active_watchers_locked():
                should_wait = self._subscribers_managed and self.isRunning()
            self._wake_event.set()
        if should_wait and QThread.currentThread() is not self:
            self.wait(2000)

    def watch(self, index: int) -> None:
        """Collect this GPU too. Re-primes vendor libraries on the worker thread without blocking."""
        with self._lock:
            if self._released or type(self).is_quitting():
                return
            old_indices = self._effective_indices_locked()
            if index in old_indices and self.isRunning():
                return
            self._manual_indices.add(index)
            new_indices = self._effective_indices_locked()
            if new_indices != old_indices:
                self._reload_event.set()
                self._restart_if_active = True
            if not self.isRunning():
                self._stop_event.clear()
                self._wake_event.clear()
                self._force_poll = False
                self._restart_if_active = False
                self.start()
            else:
                self._force_poll = True
                self._restart_if_active = True
                self._wake_event.set()

    def set_update_interval(self, update_interval: int) -> None:
        with self._lock:
            self._update_interval = update_interval
            self._wake_event.set()

    def _release_singleton(self) -> None:
        app = QCoreApplication.instance()
        if app is not None:
            with suppress(TypeError, RuntimeError):
                app.aboutToQuit.disconnect(self._on_about_to_quit)
        with type(self)._class_lock:
            if type(self)._instance is self:
                type(self)._instance = None
            type(self)._retiring.discard(self)

    @pyqtSlot()
    def _on_about_to_quit(self) -> None:
        type(self)._quitting = True
        if not self.stop():
            if self.wait(2000):
                self._release_singleton()
            else:
                logger.warning("GpuWorker still running at quit after 2000ms; keeping tracked until exit.")

    @pyqtSlot()
    def _on_thread_finished(self) -> None:
        release = False
        with self._lock:
            if type(self).is_quitting():
                release = True
                self._released = True
            elif (
                self._restart_if_active
                and not self._stop_event.is_set()
                and not self._released
                and not self.isRunning()
                and self._has_active_watchers_locked()
            ):
                self._restart_if_active = False
                self._stop_event.clear()
                self._wake_event.clear()
                self._force_poll = False
                self.start()
            elif self._stop_event.is_set():
                release = True
                self._released = True
        if release:
            self._release_singleton()
        else:
            with type(self)._class_lock:
                type(self)._retiring.discard(self)

    def _finish_stop(self, running: bool, timeout_ms: int = 2000) -> bool:
        stopped = self.wait(timeout_ms) if running else True
        if stopped:
            self._release_singleton()
        else:
            logger.warning("GpuWorker did not stop within %dms; keeping tracked until exit.", timeout_ms)
        return stopped

    def stop(self, timeout_ms: int = 2000) -> bool:
        cls = type(self)
        with cls._class_lock:
            with self._lock:
                self._stop_event.set()
                self._released = True
                self._wake_event.set()
                running = self.isRunning()
            if cls._instance is self:
                cls._instance = None
            if running:
                cls._retiring.add(self)
        return self._finish_stop(running, timeout_ms)

    def run(self) -> None:
        while True:
            with self._lock:
                if self._stop_event.is_set():
                    return
                if not self._has_active_watchers_locked():
                    self._restart_if_active = True
                    return
                indices = self._effective_indices_locked()
                if not indices:
                    return
                self._reload_event.clear()
                self._force_poll = False
                self._restart_if_active = False
                self._wake_event.clear()

            api = GpuApi(indices)
            try:
                try:
                    api.prime()
                except Exception as e:
                    logger.error("GpuWorker prime error: %s", e)
                    return
                if self._stop_event.is_set():
                    return
                if self._reload_event.is_set():
                    continue
                available = api.available_indices()
                missing = indices - available
                if missing:
                    logger.warning(
                        "GpuWorker gpu_index %s not found. Available indices: %s", missing, sorted(available)
                    )
                if not (indices & available):
                    with self._lock:
                        if self._reload_event.is_set() and not self._stop_event.is_set():
                            continue
                    return

                while True:
                    with self._lock:
                        if self._stop_event.is_set():
                            return
                        if not self._has_active_watchers_locked():
                            self._restart_if_active = True
                            return
                        if self._reload_event.is_set():
                            break
                        self._force_poll = False
                        self._restart_if_active = False
                        self._wake_event.clear()

                    started = time.perf_counter()
                    try:
                        data = api.collect()
                        with self._lock:
                            should_emit = not self._stop_event.is_set() and self._has_active_watchers_locked()
                        if should_emit:
                            self.last = data
                            self.data_ready.emit(data)
                    except Exception as e:
                        logger.error("GpuWorker %s", e)
                        with self._lock:
                            should_emit = not self._stop_event.is_set() and self._has_active_watchers_locked()
                        if should_emit:
                            self.data_ready.emit([])

                    while True:
                        with self._lock:
                            if self._stop_event.is_set():
                                return
                            if not self._has_active_watchers_locked():
                                self._restart_if_active = True
                                return
                            if self._reload_event.is_set():
                                break
                            if self._force_poll:
                                self._force_poll = False
                                break
                            interval_ms = self._effective_interval_locked()
                            elapsed_ms = (time.perf_counter() - started) * 1000.0
                            remaining_s = (interval_ms - elapsed_ms) / 1000.0
                            if remaining_s <= 0:
                                break
                            self._wake_event.clear()
                        self._wake_event.wait(remaining_s)

                    if self._reload_event.is_set():
                        break
            finally:
                api.close()
