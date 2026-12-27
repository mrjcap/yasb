import json
import logging
import threading
from collections.abc import Callable
from ctypes import byref, create_string_buffer
from ctypes.wintypes import DWORD, HANDLE

from core.app.log import CLI_LOG_DATETIME, CLI_LOG_FORMAT, ColoredFormatter
from core.cli.pipe import (
    BUFSIZE,
    CLI_SERVER_PIPE_NAME,
    LOG_SERVER_PIPE_NAME,
    decode_messages,
    encode_message,
)
from core.utils.win32.bindings.kernel32 import (
    CancelIoEx,
    CloseHandle,
    ConnectNamedPipe,
    CreateEvent,
    CreateNamedPipe,
    DisconnectNamedPipe,
    GetLastError,
    GetOverlappedResult,
    ReadFileOverlapped,
    ResetEvent,
    SetEvent,
    WaitForMultipleObjects,
    WaitForSingleObject,
    WriteFile,
    kernel32,
)
from core.utils.win32.constants import (
    ERROR_IO_PENDING,
    ERROR_MORE_DATA,
    ERROR_PIPE_CONNECTED,
    FILE_FLAG_OVERLAPPED,
    INFINITE,
    INVALID_HANDLE_VALUE,
    PIPE_ACCESS_DUPLEX,
    PIPE_READMODE_MESSAGE,
    PIPE_TYPE_MESSAGE,
    PIPE_WAIT,
    WAIT_OBJECT_0,
)
from core.utils.win32.structs import OVERLAPPED
from settings import CLI_VERSION

logger = logging.getLogger("cli_server")

_MAX_PIPE_MESSAGE_BYTES = BUFSIZE * 16
_LOG_WRITE_TIMEOUT_MS = 1000


def _wait_overlapped(
    handle: int,
    ov: OVERLAPPED,
    ov_event: int,
    stop_win32_event: int | None,
    stop_event: threading.Event,
    timeout_ms: int = INFINITE,
) -> bool:
    """Wait for an overlapped I/O operation to complete, cancelling it on stop or timeout."""
    if stop_win32_event:
        handles = (HANDLE * 2)(ov_event, stop_win32_event)
        wait_res = WaitForMultipleObjects(2, handles, False, timeout_ms)
        if wait_res == WAIT_OBJECT_0:
            return True
        CancelIoEx(handle, byref(ov))
        GetOverlappedResult(handle, byref(ov), True)
        return False

    elapsed = 0
    while not stop_event.is_set():
        step = 100 if timeout_ms == INFINITE else min(100, max(0, timeout_ms - elapsed))
        if WaitForSingleObject(ov_event, step) == WAIT_OBJECT_0:
            return True
        if timeout_ms != INFINITE:
            elapsed += step
            if elapsed >= timeout_ms:
                break
    CancelIoEx(handle, byref(ov))
    GetOverlappedResult(handle, byref(ov), True)
    return False


def _connect_named_pipe_interruptible(handle: int, stop_win32_event: int | None, stop_event: threading.Event) -> bool:
    """Wait for a client to connect to an overlapped named pipe, aborting immediately when stopped."""
    if stop_event.is_set():
        return False
    ov_event = CreateEvent(None, True, False, None)
    if not ov_event:
        return False
    try:
        ov = OVERLAPPED()
        ov.hEvent = ov_event
        if ConnectNamedPipe(handle, byref(ov)):
            return True
        err = GetLastError()
        if err == ERROR_PIPE_CONNECTED:
            return True
        if err != ERROR_IO_PENDING:
            return False

        if not _wait_overlapped(handle, ov, ov_event, stop_win32_event, stop_event):
            return False
        ok, _ = GetOverlappedResult(handle, byref(ov), False)
        return ok
    finally:
        CloseHandle(ov_event)


def _read_overlapped(
    handle: int,
    bufsize: int,
    stop_win32_event: int | None,
    stop_event: threading.Event,
    max_bytes: int = _MAX_PIPE_MESSAGE_BYTES,
) -> tuple[bool, bytes]:
    """Read a complete message from a FILE_FLAG_OVERLAPPED message-mode named pipe."""
    if stop_event.is_set():
        return False, b""
    ov_event = CreateEvent(None, True, False, None)
    if not ov_event:
        return False, b""
    try:
        chunks: list[bytes] = []
        total = 0
        while not stop_event.is_set():
            ResetEvent(ov_event)
            ov = OVERLAPPED()
            ov.hEvent = ov_event
            buf = create_string_buffer(bufsize)
            ok = ReadFileOverlapped(handle, buf, byref(ov))
            if not ok:
                err = GetLastError()
                if err == ERROR_IO_PENDING:
                    if not _wait_overlapped(handle, ov, ov_event, stop_win32_event, stop_event):
                        return False, b""
                    ok, nbytes = GetOverlappedResult(handle, byref(ov), False)
                    if not ok and GetLastError() != ERROR_MORE_DATA:
                        return False, b""
                elif err == ERROR_MORE_DATA:
                    _, nbytes = GetOverlappedResult(handle, byref(ov), False)
                else:
                    return False, b""
            else:
                _, nbytes = GetOverlappedResult(handle, byref(ov), False)
            total += nbytes
            if total > max_bytes:
                return False, b""
            chunks.append(buf.raw[:nbytes])
            if ok:
                return True, b"".join(chunks)
        return False, b""
    finally:
        CloseHandle(ov_event)


def _wait_client_close(
    handle: int,
    stop_win32_event: int | None,
    stop_event: threading.Event,
    timeout_ms: int = 500,
) -> None:
    """Wait briefly for the client to read our reply and close its pipe handle so
    DisconnectNamedPipe does not discard unread reply bytes from the kernel buffer."""
    if stop_event.is_set():
        return
    ov_event = CreateEvent(None, True, False, None)
    if not ov_event:
        return
    try:
        ov = OVERLAPPED()
        ov.hEvent = ov_event
        buf = create_string_buffer(1)
        if not ReadFileOverlapped(handle, buf, byref(ov)) and GetLastError() == ERROR_IO_PENDING:
            _wait_overlapped(handle, ov, ov_event, stop_win32_event, stop_event, timeout_ms=timeout_ms)
    finally:
        CloseHandle(ov_event)


def _write_overlapped(
    handle: int,
    data: bytes,
    stop_win32_event: int | None,
    stop_event: threading.Event,
    timeout_ms: int = INFINITE,
) -> bool:
    """Write bytes to a FILE_FLAG_OVERLAPPED named pipe, aborting cleanly on stop or timeout."""
    if stop_event.is_set():
        return False
    ov_event = CreateEvent(None, True, False, None)
    if not ov_event:
        return False
    try:
        ov = OVERLAPPED()
        ov.hEvent = ov_event
        buf = create_string_buffer(data, len(data))
        bytes_written = DWORD(0)
        ok = bool(kernel32.WriteFile(handle, buf, len(data), byref(bytes_written), byref(ov)))
        if ok:
            return True
        if GetLastError() != ERROR_IO_PENDING:
            return False
        if not _wait_overlapped(handle, ov, ov_event, stop_win32_event, stop_event, timeout_ms=timeout_ms):
            return False
        ok, _ = GetOverlappedResult(handle, byref(ov), False)
        return ok
    finally:
        CloseHandle(ov_event)


class PipeLogHandler(logging.Handler):
    """Custom logging handler to write log messages to a pipe"""

    def __init__(
        self,
        pipe_handle: int,
        stop_win32_event: int | None = None,
        stop_event: threading.Event | None = None,
    ):
        super().__init__()
        self.pipe_handle: int | None = pipe_handle
        self._stop_win32_event = stop_win32_event
        self._stop_event = stop_event
        self._closed = False

    def emit(self, record: logging.LogRecord):
        """Emit a log record to the pipe"""
        # NOTE: Do not use logging prints here as it will create an infinite loop
        handle = self.pipe_handle
        if self._closed or not handle or handle == INVALID_HANDLE_VALUE:
            return
        try:
            fmt = self.format(record)
            msg = json.dumps({"type": "DATA", "data": fmt}).encode("utf-8") + b"\0"
            if self._stop_event is not None:
                success = _write_overlapped(
                    handle,
                    msg,
                    self._stop_win32_event,
                    self._stop_event,
                    timeout_ms=_LOG_WRITE_TIMEOUT_MS,
                )
            else:
                success = WriteFile(handle, msg)
            if not success and not self._closed:
                print(f"PipeLogHandler emit failed. Err: {GetLastError()}")
        except OSError as e:
            print(f"PipeLogHandler emit failed: {e}")

    def close(self):
        self.acquire()
        try:
            self._closed = True
            self.pipe_handle = None
        finally:
            self.release()
        super().close()


class LogPipeServer:
    """
    Dedicated server for handling logging connections.
    This runs in its own thread to avoid blocking the main command pipe.
    """

    def __init__(self):
        self._lifecycle_lock = threading.Lock()
        self._handle_lock = threading.Lock()
        self.stop_event = threading.Event()
        self._stop_win32_event: int | None = CreateEvent(None, True, False, None)
        self._conn_close_event: int | None = None
        self.log_pipe_handle: int | None = None
        self.server_thread: threading.Thread | None = None

    def start(self):
        """Start the logging pipe server"""
        with self._lifecycle_lock:
            if self.server_thread is not None and self.server_thread.is_alive():
                return
            self.stop_event.clear()
            if not self._stop_win32_event:
                self._stop_win32_event = CreateEvent(None, True, False, None)
            if self._stop_win32_event:
                ResetEvent(self._stop_win32_event)
            self.server_thread = threading.Thread(target=self._run_server, daemon=True)
            self.server_thread.name = "LogPipeServer"
            self.server_thread.start()

    def stop(self):
        """Stop the logging pipe server"""
        with self._lifecycle_lock:
            self.stop_event.set()
            if self._stop_win32_event:
                SetEvent(self._stop_win32_event)
            server_thread = self.server_thread
        with self._handle_lock:
            if self._conn_close_event:
                SetEvent(self._conn_close_event)
            handle = self.log_pipe_handle
            if handle and handle != INVALID_HANDLE_VALUE:
                CancelIoEx(handle, None)
        if server_thread and server_thread.is_alive() and threading.current_thread() is not server_thread:
            server_thread.join(timeout=1.0)
        with self._lifecycle_lock:
            if (self.server_thread is None or not self.server_thread.is_alive()) and self._stop_win32_event:
                CloseHandle(self._stop_win32_event)
                self._stop_win32_event = None

    def _close_pipe_handle(self, handle: int, conn_close_event: int | None = None) -> None:
        with self._handle_lock:
            if self.log_pipe_handle == handle:
                self.log_pipe_handle = None
            if conn_close_event is not None and self._conn_close_event == conn_close_event:
                self._conn_close_event = None
            DisconnectNamedPipe(handle)
            CloseHandle(handle)
            if conn_close_event:
                CloseHandle(conn_close_event)

    def _run_server(self):
        """Run the logging pipe server loop"""
        while not self.stop_event.is_set():
            # Create a new pipe
            handle = CreateNamedPipe(
                LOG_SERVER_PIPE_NAME,
                PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED,
                PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE | PIPE_WAIT,
                10,
                BUFSIZE,
                BUFSIZE,
                0,
                None,
            )

            # Check the handle
            if handle == INVALID_HANDLE_VALUE:
                logger.error("Log pipe server failed to create handle. Err: %s", GetLastError())
                self.stop_event.wait(1.0)
                continue

            with self._handle_lock:
                self.log_pipe_handle = handle
            # Wait for a client to connect
            if not _connect_named_pipe_interruptible(handle, self._stop_win32_event, self.stop_event):
                self._close_pipe_handle(handle)
                if self.stop_event.is_set():
                    break
                logger.error("Log pipe server failed to connect. Err: %s", GetLastError())
                self.stop_event.wait(0.1)
                continue

            if self.stop_event.is_set():
                self._close_pipe_handle(handle)
                break

            root_logger = logging.getLogger()
            conn_close_event: int | None = CreateEvent(None, True, False, None)
            with self._handle_lock:
                self._conn_close_event = conn_close_event
            handler = PipeLogHandler(
                handle,
                stop_win32_event=conn_close_event or self._stop_win32_event,
                stop_event=self.stop_event,
            )
            handler.setLevel(root_logger.handlers[0].level if root_logger.handlers else logging.INFO)
            formatter = ColoredFormatter(CLI_LOG_FORMAT, datefmt=CLI_LOG_DATETIME)
            handler.setFormatter(formatter)
            root_logger.addHandler(handler)

            try:
                while not self.stop_event.is_set():
                    ok, data = _read_overlapped(handle, BUFSIZE, self._stop_win32_event, self.stop_event)
                    if not ok or len(data) == 0:
                        if not self.stop_event.is_set():
                            self.stop_event.wait(0.1)
                        break

                    msgs = decode_messages(data)
                    if not msgs:
                        if not self.stop_event.is_set():
                            self.stop_event.wait(0.1)
                        break

                    if any(msg.get("type") == "PING" for msg in msgs):
                        pong = encode_message({"type": "PONG"})
                        if pong is None or not _write_overlapped(handle, pong, self._stop_win32_event, self.stop_event):
                            logger.error("Write pong failed. Err: %s", GetLastError())
                            self.stop_event.wait(0.1)
                            break
                        self.stop_event.wait(timeout=1.0)
            except Exception:
                logger.exception("Log pipe server connection error")
            finally:
                root_logger.removeHandler(handler)
                with self._handle_lock:
                    if conn_close_event and self._conn_close_event == conn_close_event:
                        SetEvent(conn_close_event)
                handler.close()
                self._close_pipe_handle(handle, conn_close_event)


class CliPipeHandler:
    """
    Handles named pipe communication for CLI commands.
    Creates a server that listens for commands and executes them via the provided callback.
    """

    def __init__(self, cli_command: Callable[[str], None]):
        """
        Initialize the pipe handler.

        Args:
            cli_command: Callback function to execute received commands
        """
        self.cli_command = cli_command
        self._lifecycle_lock = threading.Lock()
        self._handle_lock = threading.Lock()
        self.server_thread: threading.Thread | None = None
        self.stop_event = threading.Event()
        self._stop_win32_event: int | None = CreateEvent(None, True, False, None)
        self._pipe_handle: int | None = None
        self.log_server = LogPipeServer()

    def start_cli_pipe_server(self):
        """
        Start the Named Pipe server to listen for incoming commands.
        """
        with self._lifecycle_lock:
            if self.server_thread is not None and self.server_thread.is_alive():
                return
            self.stop_event.clear()
            if not self._stop_win32_event:
                self._stop_win32_event = CreateEvent(None, True, False, None)
            if self._stop_win32_event:
                ResetEvent(self._stop_win32_event)
            self.server_thread = threading.Thread(target=self._run_server, daemon=True)
            self.server_thread.name = "CLIPipeServer"
            self.server_thread.start()
        self.log_server.start()

    def stop_cli_pipe_server(self):
        """
        Stop the Named Pipe server cleanly without blocking.
        """
        try:
            with self._lifecycle_lock:
                self.stop_event.set()
                if self._stop_win32_event:
                    SetEvent(self._stop_win32_event)
                server_thread = self.server_thread
            if threading.current_thread() is not server_thread:
                with self._handle_lock:
                    handle = self._pipe_handle
                    if handle and handle != INVALID_HANDLE_VALUE:
                        CancelIoEx(handle, None)
            self.log_server.stop()
            if server_thread and server_thread.is_alive() and threading.current_thread() is not server_thread:
                server_thread.join(timeout=1.0)
            with self._lifecycle_lock:
                if (self.server_thread is None or not self.server_thread.is_alive()) and self._stop_win32_event:
                    CloseHandle(self._stop_win32_event)
                    self._stop_win32_event = None
        except Exception as e:
            logger.error("Error stopping CLI server: %s", e)

    def _close_pipe_handle(self, handle: int) -> None:
        with self._handle_lock:
            if self._pipe_handle == handle:
                self._pipe_handle = None
            DisconnectNamedPipe(handle)
            CloseHandle(handle)

    def _run_server(self):
        """Internal method to run the server loop"""
        logger.info("CLI server started v%s", CLI_VERSION)

        while not self.stop_event.is_set():
            handle = CreateNamedPipe(
                CLI_SERVER_PIPE_NAME,
                PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED,
                PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE | PIPE_WAIT,
                10,
                BUFSIZE,
                BUFSIZE,
                0,
                None,
            )
            if handle == INVALID_HANDLE_VALUE:
                logger.error("CLI pipe server failed to create handle. Err: %s", GetLastError())
                self.stop_event.wait(1.0)
                continue

            with self._handle_lock:
                self._pipe_handle = handle
            # Wait for a client to connect
            if not _connect_named_pipe_interruptible(handle, self._stop_win32_event, self.stop_event):
                self._close_pipe_handle(handle)
                if self.stop_event.is_set():
                    break
                logger.error("Cli handler server failed to connect")
                self.stop_event.wait(0.1)
                continue

            try:
                if not self.stop_event.is_set():
                    self._handle_client_connection(handle)
            except Exception:
                logger.exception("CLI pipe server connection error")
            finally:
                self._close_pipe_handle(handle)

    def _handle_client_connection(self, pipe: int):
        """Handle a client connection and process commands"""
        if self.stop_event.is_set():
            return None
        success, data = _read_overlapped(pipe, BUFSIZE, self._stop_win32_event, self.stop_event)
        if not success or len(data) == 0 or self.stop_event.is_set():
            return None

        try:
            full_command = data.decode("utf-8").strip()
        except UnicodeDecodeError:
            logger.warning("CLI server received non-UTF-8 command payload")
            if _write_overlapped(pipe, b"CLI Invalid Encoding", self._stop_win32_event, self.stop_event):
                _wait_client_close(pipe, self._stop_win32_event, self.stop_event)
            return None

        # Get just the base command for comparison
        command = full_command.split()[0].lower() if full_command else ""

        logger.info("CLI server received command: %s", full_command)

        if command in ["stop", "reload", "show-bar", "hide-bar", "toggle-bar"]:
            if self.stop_event.is_set():
                return None
            success = _write_overlapped(pipe, b"ACK", self._stop_win32_event, self.stop_event)
            if not success:
                logger.error("Write ACK failed. Err: %s", GetLastError())
                return None

            if self.stop_event.is_set():
                return None
            # Execute command
            try:
                self.cli_command(full_command)
            except Exception:
                logger.exception("CLI command callback failed for %r", full_command)
            _wait_client_close(pipe, self._stop_win32_event, self.stop_event)
        else:
            if _write_overlapped(pipe, b"CLI Unknown Command", self._stop_win32_event, self.stop_event):
                _wait_client_close(pipe, self._stop_win32_event, self.stop_event)
