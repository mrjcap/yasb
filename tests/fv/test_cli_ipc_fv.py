# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false, reportUnknownMemberType=false

"""Formal-verification regression tests for cli-ipc-and-single-instance (CLI-001..CLI-007)."""

from __future__ import annotations

import json
import logging
import sys
import threading
from typing import Any

import pytest

import cli as cli_mod
from core.cli import pipe as pipe_mod
from core.cli import server as server_mod
from core.utils.win32.constants import (
    ERROR_IO_PENDING,
    ERROR_MORE_DATA,
    WAIT_TIMEOUT,
)

# ---------------------------------------------------------------------------
# CLI-001: Overlapped I/O on FILE_FLAG_OVERLAPPED pipe handles
# ---------------------------------------------------------------------------


def test_cli_001_read_overlapped_reassembles_more_data_chunks_with_non_null_overlapped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chunks = iter([b"hello ", b"world"])
    calls: list[tuple[int, Any]] = []
    errors = iter([ERROR_MORE_DATA, 0])

    def fake_read(handle: int, buf: Any, ov_ptr: Any) -> bool:
        assert ov_ptr is not None
        calls.append((handle, ov_ptr))
        data = next(chunks)
        buf[: len(data)] = data
        return False if data == b"hello " else True

    def fake_get_overlapped(_handle: int, _ov_ptr: Any, wait: bool) -> tuple[bool, int]:
        assert wait is False
        return (False, 6) if len(calls) == 1 else (True, 5)

    monkeypatch.setattr(server_mod, "CreateEvent", lambda *_a: 11)
    monkeypatch.setattr(server_mod, "ResetEvent", lambda _h: True)
    monkeypatch.setattr(server_mod, "CloseHandle", lambda _h: True)
    monkeypatch.setattr(server_mod, "ReadFileOverlapped", fake_read)
    monkeypatch.setattr(server_mod, "GetOverlappedResult", fake_get_overlapped)
    monkeypatch.setattr(server_mod, "GetLastError", lambda: next(errors))

    ok, payload = server_mod._read_overlapped(99, 16, 22, threading.Event())
    assert ok is True
    assert payload == b"hello world"
    assert len(calls) == 2


def test_cli_001_write_overlapped_cancels_and_drains_on_stop_or_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    def fake_write(handle: int, _buf: Any, _n: int, _written: Any, ov_ptr: Any) -> int:
        assert handle == 77
        assert ov_ptr is not None
        events.append("write_pending")
        return 0

    def fake_wait(_n: int, _handles: Any, _all: bool, timeout: int) -> int:
        events.append(f"wait:{timeout}")
        return WAIT_TIMEOUT

    def fake_cancel(handle: int, ov_ptr: Any) -> bool:
        assert handle == 77
        assert ov_ptr is not None
        events.append("cancel")
        return True

    def fake_get_overlapped(handle: int, _ov_ptr: Any, wait: bool) -> tuple[bool, int]:
        assert handle == 77
        assert wait is True
        events.append("drain_wait_true")
        return False, 0

    monkeypatch.setattr(server_mod, "CreateEvent", lambda *_a: 12)
    monkeypatch.setattr(server_mod, "CloseHandle", lambda _h: events.append("close_ov_event") or True)
    monkeypatch.setattr(server_mod.kernel32, "WriteFile", fake_write)
    monkeypatch.setattr(server_mod, "GetLastError", lambda: ERROR_IO_PENDING)
    monkeypatch.setattr(server_mod, "WaitForMultipleObjects", fake_wait)
    monkeypatch.setattr(server_mod, "CancelIoEx", fake_cancel)
    monkeypatch.setattr(server_mod, "GetOverlappedResult", fake_get_overlapped)

    ok = server_mod._write_overlapped(77, b"ACK", 22, threading.Event(), timeout_ms=50)
    assert ok is False
    assert events == ["write_pending", "wait:50", "cancel", "drain_wait_true", "close_ov_event"]


# ---------------------------------------------------------------------------
# CLI-002: LogPipeServer ordered handler teardown & PipeLogHandler close
# ---------------------------------------------------------------------------


def test_cli_002_log_pipe_server_removes_and_closes_handler_before_closing_pipe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    srv = server_mod.LogPipeServer()
    srv.stop_event.clear()
    root_logger = logging.getLogger()
    added: list[logging.Handler] = []
    real_add = root_logger.addHandler
    real_remove = root_logger.removeHandler
    real_close_handler = server_mod.PipeLogHandler.close

    def spy_add(h: logging.Handler) -> None:
        if isinstance(h, server_mod.PipeLogHandler):
            order.append("add_handler")
            added.append(h)
        real_add(h)

    def spy_remove(h: logging.Handler) -> None:
        if isinstance(h, server_mod.PipeLogHandler):
            order.append("remove_handler")
        real_remove(h)

    def spy_close_handler(self: server_mod.PipeLogHandler) -> None:
        order.append("handler_close")
        real_close_handler(self)

    def fake_create_pipe(*_a: Any) -> int:
        return 101

    def fake_connect(*_a: Any) -> bool:
        return True

    def fake_read(*_a: Any) -> tuple[bool, bytes]:
        srv.stop_event.set()
        return False, b""

    monkeypatch.setattr(root_logger, "addHandler", spy_add)
    monkeypatch.setattr(root_logger, "removeHandler", spy_remove)
    monkeypatch.setattr(server_mod.PipeLogHandler, "close", spy_close_handler)
    monkeypatch.setattr(server_mod, "CreateNamedPipe", fake_create_pipe)
    monkeypatch.setattr(server_mod, "_connect_named_pipe_interruptible", fake_connect)
    monkeypatch.setattr(server_mod, "_read_overlapped", fake_read)
    monkeypatch.setattr(server_mod, "CreateEvent", lambda *_a: 202)
    monkeypatch.setattr(server_mod, "SetEvent", lambda h: order.append(f"set_event:{h}") or True)
    monkeypatch.setattr(server_mod, "DisconnectNamedPipe", lambda h: order.append(f"disconnect:{h}") or True)
    monkeypatch.setattr(server_mod, "CloseHandle", lambda h: order.append(f"close:{h}") or True)

    srv._run_server()

    assert added and added[0] not in root_logger.handlers
    assert getattr(added[0], "pipe_handle") is None
    assert order.index("remove_handler") < order.index("set_event:202") < order.index("handler_close")
    assert order.index("handler_close") < order.index("disconnect:101") < order.index("close:101")


def test_cli_002_pipe_log_handler_emit_waits_for_close_and_skips_after_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writes: list[bytes] = []
    monkeypatch.setattr(
        server_mod,
        "_write_overlapped",
        lambda _h, data, _ev, _stop, timeout_ms=1000: (writes.append(data), True)[1],
    )
    handler = server_mod.PipeLogHandler(55, stop_win32_event=66, stop_event=threading.Event())
    handler.setFormatter(logging.Formatter("%(message)s"))
    record = logging.LogRecord("t", logging.INFO, "f", 1, "before", (), None)

    handler.handle(record)
    assert len(writes) == 1
    assert json.loads(writes[0].rstrip(b"\0")) == {"type": "DATA", "data": "before"}

    handler.close()
    handler.handle(record)
    assert len(writes) == 1


# ---------------------------------------------------------------------------
# CLI-003: _handle_lock prevents CancelIoEx after CloseHandle
# ---------------------------------------------------------------------------


def test_cli_003_stop_does_not_cancel_closed_handle(monkeypatch: pytest.MonkeyPatch) -> None:
    cancelled: list[int] = []
    closed: list[int] = []

    monkeypatch.setattr(server_mod, "CreateEvent", lambda *_a: 300)
    monkeypatch.setattr(server_mod, "SetEvent", lambda _h: True)
    monkeypatch.setattr(server_mod, "CancelIoEx", lambda h, _ov: cancelled.append(h) or True)
    monkeypatch.setattr(server_mod, "DisconnectNamedPipe", lambda _h: True)
    monkeypatch.setattr(server_mod, "CloseHandle", lambda h: closed.append(h) or True)

    handler = server_mod.CliPipeHandler(lambda _cmd: None)
    handler._pipe_handle = 444
    handler._close_pipe_handle(444)
    handler.stop_cli_pipe_server()

    # Pipe handle 444 closed once (never cancelled), plus both _stop_win32_event handles (300) closed on stop.
    assert closed == [444, 300, 300]
    assert cancelled == []


# ---------------------------------------------------------------------------
# CLI-004: start() refuses to clear stop_event or spawn duplicate live thread
# ---------------------------------------------------------------------------


def test_cli_004_start_does_not_resurrect_or_duplicate_live_server_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    entered = threading.Event()

    def block_until_released() -> None:
        entered.set()
        release.wait(timeout=2.0)

    monkeypatch.setattr(server_mod, "CreateEvent", lambda *_a: 400)
    monkeypatch.setattr(server_mod, "ResetEvent", lambda _h: pytest.fail("ResetEvent must not run while thread alive"))

    log_srv = server_mod.LogPipeServer()
    log_srv.stop_event.set()
    live = threading.Thread(target=block_until_released, daemon=True)
    live.start()
    entered.wait(timeout=1.0)
    log_srv.server_thread = live

    log_srv.start()
    assert log_srv.stop_event.is_set() is True
    assert log_srv.server_thread is live

    cli_srv = server_mod.CliPipeHandler(lambda _cmd: None)
    cli_srv.stop_event.set()
    cli_srv.server_thread = live

    cli_srv.start_cli_pipe_server()
    assert cli_srv.stop_event.is_set() is True
    assert cli_srv.server_thread is live

    release.set()
    live.join(timeout=1.0)


# ---------------------------------------------------------------------------
# CLI-005: Malformed payloads and framing edge cases never crash server
# ---------------------------------------------------------------------------


def test_cli_005_pipe_decode_messages_handles_mixed_and_malformed_payloads() -> None:
    mixed = json.dumps({"type": "DATA", "data": "line1"}).encode() + b"\0" + json.dumps({"type": "PONG"}).encode()
    assert pipe_mod.decode_messages(mixed) == [{"type": "DATA", "data": "line1"}, {"type": "PONG"}]
    assert pipe_mod.decode_messages(b"\xff\xfe") is None
    assert pipe_mod.decode_messages(b"[1, 2, 3]") is None
    assert pipe_mod.decode_messages(json.dumps({"type": "DATA", "data": None}).encode()) is None
    assert pipe_mod.decode_messages(b"not-json") is None


def test_cli_005_cli_pipe_handler_survives_invalid_utf8_and_callback_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    replies: list[bytes] = []
    monkeypatch.setattr(server_mod, "CreateEvent", lambda *_a: 500)
    monkeypatch.setattr(server_mod, "_write_overlapped", lambda _h, data, *_a: (replies.append(data), True)[1])

    def boom(_cmd: str) -> None:
        raise RuntimeError("callback exploded")

    handler = server_mod.CliPipeHandler(boom)

    monkeypatch.setattr(server_mod, "_read_overlapped", lambda *_a: (True, b"\xff\xfe"))
    handler._handle_client_connection(10)
    assert replies == [b"CLI Invalid Encoding"]

    monkeypatch.setattr(server_mod, "_read_overlapped", lambda *_a: (True, b"reload"))
    handler._handle_client_connection(10)
    assert replies == [b"CLI Invalid Encoding", b"ACK"]


# ---------------------------------------------------------------------------
# CLI-006: cli.py log client closes handle and breaks inner loop on read None
# ---------------------------------------------------------------------------


def test_cli_006_log_client_closes_handle_on_disconnect_and_keeps_data_with_pong(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    closed: list[int] = []
    create_calls = 0
    write_calls = 0
    read_results = iter(
        [
            [{"type": "DATA", "data": "hello-log"}, {"type": "PONG"}],
            None,
        ]
    )

    def fake_create(*_a: Any) -> int:
        nonlocal create_calls
        create_calls += 1
        if create_calls >= 2:
            raise KeyboardInterrupt
        return 888

    def fake_write(_h: int, _msg: dict[str, str]) -> bool:
        nonlocal write_calls
        write_calls += 1
        return True

    def fake_read_messages(_h: int) -> list[dict[str, str]] | None:
        return next(read_results)

    monkeypatch.setattr(sys, "argv", ["yasbc", "log"])
    monkeypatch.setattr(cli_mod, "CreateFile", fake_create)
    monkeypatch.setattr(cli_mod, "CloseHandle", lambda h: closed.append(h) or True)
    monkeypatch.setattr(cli_mod, "write_message", fake_write)
    monkeypatch.setattr(cli_mod, "read_messages", fake_read_messages)

    cli_mod.CLIHandler().parse_arguments()

    out = capsys.readouterr().out
    assert "hello-log" in out
    assert closed == [888]
    assert write_calls == 2


# ---------------------------------------------------------------------------
# CLI-007: _handle_client_connection re-checks stop_event before cli_command
# ---------------------------------------------------------------------------


def test_cli_007_cli_pipe_handler_skips_command_when_stop_event_set_during_ack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[str] = []
    monkeypatch.setattr(server_mod, "CreateEvent", lambda *_a: 600)
    handler = server_mod.CliPipeHandler(ran.append)

    def ack_and_stop(*_a: Any) -> bool:
        handler.stop_event.set()
        return True

    monkeypatch.setattr(server_mod, "_read_overlapped", lambda *_a: (True, b"reload"))
    monkeypatch.setattr(server_mod, "_write_overlapped", ack_and_stop)

    handler._handle_client_connection(12)
    assert ran == []
