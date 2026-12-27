import ctypes
import logging
import os
import struct
import time
from ctypes.wintypes import DWORD
from threading import Event, Lock

from PIL import Image
from PyQt6.QtCore import QObject, pyqtSignal

from core.services.systray.utils import (
    IconData,
    get_dll_path,
    get_explorer_pid,
    is_dll_loaded,
    validate_icon_data,
)
from core.utils.win32.bindings.kernel32 import (
    CancelIoEx,
    CloseHandle,
    ConnectNamedPipe,
    CreateEvent,
    CreateMutex,
    CreateNamedPipe,
    DisconnectNamedPipe,
    FreeLibrary,
    GetLastError,
    GetOverlappedResult,
    GetProcAddress,
    LoadLibraryW,
    ReadFileOverlapped,
    ResetEvent,
    WaitForSingleObject,
)
from core.utils.win32.bindings.user32 import (
    EnumWindows,
    GetClassName,
    GetWindowThreadProcessId,
    PostMessage,
    PostThreadMessage,
    RegisterWindowMessage,
    SetWindowsHookEx,
    UnhookWindowsHookEx,
)
from core.utils.win32.constants import (
    ERROR_BROKEN_PIPE,
    ERROR_IO_PENDING,
    ERROR_MORE_DATA,
    ERROR_OPERATION_ABORTED,
    ERROR_PIPE_CONNECTED,
    ERROR_SUCCESS,
    FILE_FLAG_OVERLAPPED,
    INVALID_HANDLE_VALUE,
    NIF_GUID,
    NIM_ADD,
    NIM_DELETE,
    NIM_MODIFY,
    NIM_SETVERSION,
    PIPE_ACCESS_INBOUND,
    PIPE_READMODE_MESSAGE,
    PIPE_TYPE_MESSAGE,
    PIPE_WAIT,
    WAIT_FAILED,
    WAIT_OBJECT_0,
    WH_GETMESSAGE,
)
from core.utils.win32.structs import NOTIFYICONDATA, OVERLAPPED, SHELLTRAYDATA, WNDENUMPROC

logger = logging.getLogger("systray_hook")


def _find_shell_tray_hwnd(explorer_pid: int) -> int:
    """Find the Shell_TrayWnd belonging to a specific Explorer PID. Returns 0 if not found."""
    result = 0

    @WNDENUMPROC
    def _cb(hwnd: int, _: int) -> bool:
        nonlocal result
        if GetClassName(hwnd) != "Shell_TrayWnd":
            return True
        pid = DWORD()
        GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == explorer_pid:
            result = hwnd
            return False  # stop enumeration
        return True

    EnumWindows(_cb, 0)
    return result


def _inject_via_hook(dll_path: str, explorer_pid: int, stop_event: Event | None = None) -> int:
    """Inject dll_path into Explorer via SetWindowsHookEx (WH_GETMESSAGE).

    Returns the hook handle on success (caller must UnhookWindowsHookEx after pipe connects), 0 on failure.
    """
    h_dll = LoadLibraryW(dll_path)
    if not h_dll:
        logger.error("Failed to load DLL locally (err=%d)", GetLastError())
        return 0
    try:
        hook_proc = GetProcAddress(h_dll, b"GetMsgProc")
        if not hook_proc:
            logger.error("GetMsgProc not found in DLL")
            return 0
        hwnd = 0
        for _ in range(20):
            if stop_event is not None and stop_event.is_set():
                return 0
            hwnd = _find_shell_tray_hwnd(explorer_pid)
            if hwnd:
                break
            if stop_event is not None:
                if stop_event.wait(0.05):
                    return 0
            else:
                time.sleep(0.05)
        if not hwnd:
            logger.error("Shell_TrayWnd not found")
            return 0
        tid = GetWindowThreadProcessId(hwnd, None)
        if not tid:
            logger.error("GetWindowThreadProcessId failed")
            return 0
        h_hook = SetWindowsHookEx(WH_GETMESSAGE, hook_proc, h_dll, tid)
        if not h_hook:
            logger.error("SetWindowsHookExW failed (err=%d)", GetLastError())
            return 0
        # Post WM_NULL so Explorer's thread dequeues a message and loads the DLL immediately.
        PostThreadMessage(tid, 0, 0, 0)
        return h_hook
    finally:
        FreeLibrary(h_dll)


_default_inject_via_hook = _inject_via_hook

WATCHDOG_MUTEX_NAME = "Global\\YASBTrayHookAlive"
MESSAGE_PIPE_NAME = r"\\.\pipe\yasb_systray_monitor"
REATTACH_MESSAGE_NAME = "YASB_TrayHook_Reattach"
PIPE_BUFFER_SIZE = 32 * 1024
CONNECT_TIMEOUT_MS = 2000


class SystrayHook(QObject):
    update_icons = pyqtSignal()
    icon_modified = pyqtSignal(IconData)
    icon_deleted = pyqtSignal(IconData)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._running = False
        self._worker_active = False
        self._state_lock = Lock()
        self._stop_event = Event()
        self._h_mutex: int | None = None
        self._message_pipe: int | None = None
        self._h_hook: int = 0
        self._dll_already_loaded = False
        self._explorer_pid = 0

        # Create the watchdog mutex - held for entire lifetime.
        self._h_mutex = CreateMutex(None, True, WATCHDOG_MUTEX_NAME)
        if not self._h_mutex:
            logger.error("Failed to create watchdog mutex (err=%d)", GetLastError())
            self._h_mutex = None
            return

        # A message pipe that the DLL will connect to.
        # Using FILE_FLAG_OVERLAPPED for efficient waiting in a separate thread
        self._message_pipe = CreateNamedPipe(
            MESSAGE_PIPE_NAME,
            PIPE_ACCESS_INBOUND | FILE_FLAG_OVERLAPPED,
            PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE | PIPE_WAIT,
            1,
            PIPE_BUFFER_SIZE,
            PIPE_BUFFER_SIZE,
            0,
            None,
        )
        if not self._message_pipe or self._message_pipe == INVALID_HANDLE_VALUE:
            logger.error("Failed to create pipe (err=%d)", GetLastError())
            self._message_pipe = None
            CloseHandle(self._h_mutex)
            self._h_mutex = None

    def run(self) -> None:
        """Own the worker's I/O resources and retry sessions until shutdown."""
        with self._state_lock:
            if self._worker_active:
                return
            if self._message_pipe is None:
                logger.error("Pipe not initialized")
                return
            pipe = self._message_pipe
            self._stop_event.clear()
            self._running = True
            self._worker_active = True

        h_event = 0
        try:
            h_event = CreateEvent(None, True, False, None)
            if not h_event:
                logger.error("Failed to create pipe event (err=%d)", GetLastError())
                return
            buffer = ctypes.create_string_buffer(PIPE_BUFFER_SIZE)

            # Retry after Explorer restarts or injection fails.
            while self._running:
                if not self._ensure_injected():
                    continue
                reattached = self._run_pipe_session(pipe, h_event, buffer)
                self._stop_event.wait(0.05 if reattached else 3)
        finally:
            with self._state_lock:
                self._running = False
                self._unhook()
                CloseHandle(pipe)
                self._message_pipe = None
                self._worker_active = False
            if h_event:
                CloseHandle(h_event)

    def destroy(self):
        """Clean up the hook"""
        with self._state_lock:
            self._running = False
            self._stop_event.set()
            self._unhook()
            if self._message_pipe is not None:
                if self._worker_active:
                    # The worker drains cancellation before releasing its OVERLAPPED and buffer.
                    CancelIoEx(self._message_pipe)
                else:
                    CloseHandle(self._message_pipe)
                    self._message_pipe = None
            if self._h_mutex is not None:
                CloseHandle(self._h_mutex)
                self._h_mutex = None

    def _ensure_injected(self) -> bool:
        """Find Explorer and inject the DLL if needed, backing off on failure."""
        pid = get_explorer_pid()
        if not pid:
            self._stop_event.wait(1)
            return False
        if not self._running:
            return False

        dll_path = get_dll_path()  # Raises if the architecture is unsupported.
        self._explorer_pid = pid
        if is_dll_loaded(pid, os.path.basename(dll_path)):
            self._dll_already_loaded = True
            return self._running

        self._dll_already_loaded = False
        logger.info("Injecting into Explorer (PID: %s)", pid)
        if _inject_via_hook is _default_inject_via_hook:
            h_hook = _inject_via_hook(dll_path, pid, self._stop_event)
        else:
            h_hook = _inject_via_hook(dll_path, pid)
        if not h_hook:
            logger.error("Injection failed, retrying in 5s")
            self._stop_event.wait(5)
            return False

        with self._state_lock:
            # Injection can finish after destroy() has already run.
            if not self._running:
                UnhookWindowsHookEx(h_hook)
                return False
            self._h_hook = h_hook
        return True

    def _request_reattach(self) -> bool:
        """Wake a DLL left in passive passthrough mode so it reconnects to the pipe."""
        pid = getattr(self, "_explorer_pid", 0) or get_explorer_pid()
        if not pid:
            return False
        hwnd = _find_shell_tray_hwnd(pid)
        if not hwnd:
            return False
        msg = RegisterWindowMessage(REATTACH_MESSAGE_NAME)
        if not msg:
            return False
        logger.info("Requesting systray hook reattach on Shell_TrayWnd (PID: %s)", pid)
        return bool(PostMessage(hwnd, msg, 0, 0))

    def _run_pipe_session(self, pipe: int, h_event: int, buffer: ctypes.Array[ctypes.c_char]) -> bool:
        """Connect and process messages until the DLL disconnects or shutdown begins."""
        reattach_needed = False
        try:
            if self._running:
                if not self._connect_pipe(pipe, h_event):
                    reattach_needed = self._running and getattr(self, "_dll_already_loaded", False)
                elif self._running:
                    with self._state_lock:
                        self._unhook()
                    self.update_icons.emit()

                    while self._running:
                        message = self._read_message(pipe, h_event, buffer)
                        if message is None or not self._running:
                            break
                        self._process_message(message)
        except OSError as e:
            if self._running and e.winerror not in (ERROR_BROKEN_PIPE, ERROR_OPERATION_ABORTED):
                logger.error("Worker error: %s", e)
        except Exception as e:
            if self._running:
                logger.error("Worker error: %s", e)
        finally:
            # A failed connection must release its hook before another injection attempt.
            with self._state_lock:
                self._unhook()
            DisconnectNamedPipe(pipe)
        if reattach_needed and self._running:
            return self._request_reattach()
        return False

    def _connect_pipe(self, pipe: int, h_event: int) -> bool:
        overlapped = OVERLAPPED(hEvent=h_event)
        ResetEvent(h_event)
        if ConnectNamedPipe(pipe, ctypes.byref(overlapped)):
            return True
        error = GetLastError()
        if error == ERROR_PIPE_CONNECTED:
            return True
        if error != ERROR_IO_PENDING:
            raise ctypes.WinError(error)
        if not self._wait_for_io(pipe, overlapped, timeout_ms=CONNECT_TIMEOUT_MS):
            return False
        success, _ = GetOverlappedResult(pipe, ctypes.byref(overlapped), False)
        if not success:
            raise ctypes.WinError(GetLastError())
        return True

    def _read_message(self, pipe: int, h_event: int, buffer: ctypes.Array[ctypes.c_char]) -> bytes | None:
        chunks: list[bytes] = []
        while self._running:
            overlapped = OVERLAPPED(hEvent=h_event)
            ResetEvent(h_event)
            success = ReadFileOverlapped(pipe, buffer, ctypes.byref(overlapped))
            error = ERROR_SUCCESS if success else GetLastError()
            if error == ERROR_IO_PENDING:
                if not self._wait_for_io(pipe, overlapped):
                    return None
            elif error not in (ERROR_SUCCESS, ERROR_MORE_DATA):
                raise ctypes.WinError(error)

            success, n_read = GetOverlappedResult(pipe, ctypes.byref(overlapped), False)
            error = ERROR_SUCCESS if success else GetLastError()
            if error not in (ERROR_SUCCESS, ERROR_MORE_DATA):
                raise ctypes.WinError(error)
            chunks.append(buffer.raw[:n_read])
            if error == ERROR_SUCCESS:
                return b"".join(chunks)
        return None

    def _wait_for_io(self, pipe: int, overlapped: OVERLAPPED, timeout_ms: int | None = None) -> bool:
        """Wait for completion, or cancel and drain the operation before returning."""
        completed = False
        poll_ms = 500
        waited_ms = 0
        deadline = time.monotonic() + (timeout_ms / 1000.0) if timeout_ms is not None else None
        try:
            while self._running:
                wait_result = WaitForSingleObject(overlapped.hEvent, poll_ms)
                if wait_result == WAIT_OBJECT_0:
                    completed = True
                    return True
                if wait_result == WAIT_FAILED:
                    raise ctypes.WinError(GetLastError())
                if timeout_ms is not None:
                    waited_ms += poll_ms
                    if waited_ms >= timeout_ms or (deadline is not None and time.monotonic() >= deadline):
                        return False
            return False
        finally:
            if not completed:
                CancelIoEx(pipe, ctypes.byref(overlapped))
                GetOverlappedResult(pipe, ctypes.byref(overlapped), True)

    def _process_message(self, data_bytes: bytes) -> None:
        """Processes a message from the explorer hook"""
        if len(data_bytes) < 4:
            return

        msg_type = struct.unpack_from("=I", data_bytes)[0]

        if msg_type == 1:
            msg = data_bytes[4:].decode("utf-8", errors="ignore")
            logger.info(msg.strip())
        elif msg_type == 2:
            if len(data_bytes) < 28:
                logger.error("Invalid COPYDATA message size: %s", len(data_bytes))
                return

            header_fmt = "=IQIIII"  # type, dwData, cbData, iconWidth, iconHeight, iconDataSize
            header_size = struct.calcsize(header_fmt)
            _type, _dw_data, cb_data, icon_w, icon_h, icon_data_size = struct.unpack_from(header_fmt, data_bytes)

            # Payload
            cursor = header_size
            if len(data_bytes) < cursor + cb_data or cb_data < ctypes.sizeof(SHELLTRAYDATA):
                logger.warning(
                    "Ignoring short COPYDATA payload: cbData=%d, total=%d, expected>=%d",
                    cb_data,
                    len(data_bytes),
                    ctypes.sizeof(SHELLTRAYDATA),
                )
                return
            payload = data_bytes[cursor : cursor + cb_data]

            # Use ctypes to cast payload
            tray_message = SHELLTRAYDATA.from_buffer_copy(payload)
            icon_data: NOTIFYICONDATA = tray_message.icon_data

            # Icon
            icon = None
            if icon_data_size > 0:
                cursor += cb_data
                expected_icon_bytes = icon_w * icon_h * 4
                rgba_bytes = data_bytes[cursor : cursor + icon_data_size]
                if (
                    icon_w == 0
                    or icon_h == 0
                    or len(data_bytes) < cursor + icon_data_size
                    or len(rgba_bytes) < expected_icon_bytes
                ):
                    logger.warning(
                        "Ignoring truncated icon RGBA data: %dx%d, got=%d, expected=%d",
                        icon_w,
                        icon_h,
                        len(rgba_bytes),
                        expected_icon_bytes,
                    )
                    return
                icon = Image.frombytes("RGBA", (icon_w, icon_h), bytes(rgba_bytes[:expected_icon_bytes]))  # type: ignore

            if tray_message.message_type in {NIM_ADD, NIM_MODIFY, NIM_SETVERSION}:
                validated_data = validate_icon_data(icon_data, icon)
                validated_data.message_type = tray_message.message_type
                self.icon_modified.emit(validated_data)
            elif tray_message.message_type == NIM_DELETE:
                self.icon_deleted.emit(
                    IconData(
                        hWnd=icon_data.hWnd,
                        uID=icon_data.uID,
                        guid=icon_data.guidItem.to_uuid() if icon_data.uFlags & NIF_GUID else None,
                    )
                )

    def _unhook(self) -> None:
        """Release the injection hook. The caller must hold _state_lock."""
        if self._h_hook:
            UnhookWindowsHookEx(self._h_hook)
            self._h_hook = 0
