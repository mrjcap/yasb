"""winget's upgradable packages.

winget prints only a table, and cuts long names and ids to fit its console. Captured through a pipe it has no
console and cuts them short, so it runs in a wide pseudo-console (ConPTY) instead. The table is read by where each
column starts, not by its titles, which Windows translates.
"""

import ctypes
import ctypes.wintypes
import re
import shutil
import subprocess
import threading
import unicodedata
from typing import Any

from core.services.updates.terminal import open_terminal, quote
from core.utils.win32.bindings.kernel32 import kernel32
from core.utils.win32.constants import (
    EXTENDED_STARTUPINFO_PRESENT,
    PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE,
    STARTF_USESTDHANDLES,
    WAIT_OBJECT_0,
    WAIT_TIMEOUT,
)
from core.utils.win32.structs import COORD, PROCESS_INFORMATION, STARTUPINFOEXW

NAME = "Winget"
CHECK_COMMAND = "winget upgrade --include-unknown --accept-source-agreements --disable-interactivity"
TIMEOUT_S = 120
# WinGet non-zero exit codes that represent "no upgradable packages found" rather than a tool failure
_WINGET_OK_EXIT_CODES = frozenset({0, 0x8A150014, 0x8A15002B})

if hasattr(kernel32, "GetExitCodeProcess") and getattr(kernel32.GetExitCodeProcess, "argtypes", None) is None:
    kernel32.GetExitCodeProcess.argtypes = [ctypes.wintypes.HANDLE, ctypes.POINTER(ctypes.wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = ctypes.wintypes.BOOL

# The VT escape sequences the pseudo-console writes
_ESCAPES = re.compile(
    r"\x1b\[[?>=!]?[0-9;]*[A-Za-z]"  # CSI, private modes too
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC
    r"|\x1b[()][A-Za-z0-9]"  # charset select
)


def installed() -> bool:
    return shutil.which("winget") is not None


def _capture(command: str, timeout_s: int = TIMEOUT_S, columns: int = 500) -> str | None:
    """What the command writes in a pseudo-console this many columns wide, or None when it cannot run."""
    handle = ctypes.wintypes.HANDLE
    in_read, in_write, out_read, out_write = handle(), handle(), handle(), handle()
    if not kernel32.CreatePipe(ctypes.byref(in_read), ctypes.byref(in_write), None, 0):
        return None
    if not kernel32.CreatePipe(ctypes.byref(out_read), ctypes.byref(out_write), None, 0):
        kernel32.CloseHandle(in_read)
        kernel32.CloseHandle(in_write)
        return None

    console = handle()
    if kernel32.CreatePseudoConsole(COORD(columns, 30), in_read, out_write, 0, ctypes.byref(console)) != 0:
        for pipe in (in_read, in_write, out_read, out_write):
            kernel32.CloseHandle(pipe)
        return None
    kernel32.CloseHandle(out_write)
    kernel32.CloseHandle(in_read)

    size = ctypes.c_size_t()
    kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
    if size.value == 0:
        kernel32.ClosePseudoConsole(console)
        kernel32.CloseHandle(out_read)
        kernel32.CloseHandle(in_write)
        return None
    attributes = (ctypes.c_byte * size.value)()
    if not kernel32.InitializeProcThreadAttributeList(ctypes.byref(attributes), 1, 0, ctypes.byref(size)):
        kernel32.ClosePseudoConsole(console)
        kernel32.CloseHandle(out_read)
        kernel32.CloseHandle(in_write)
        return None
    if not kernel32.UpdateProcThreadAttribute(
        ctypes.byref(attributes), 0, PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE, console, ctypes.sizeof(handle), None, None
    ):
        kernel32.DeleteProcThreadAttributeList(ctypes.byref(attributes))
        kernel32.ClosePseudoConsole(console)
        kernel32.CloseHandle(out_read)
        kernel32.CloseHandle(in_write)
        return None
    startup = STARTUPINFOEXW(lpAttributeList=ctypes.addressof(attributes))
    startup.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
    # No standard handles of YASB's own, or winget writes to them instead of the pseudo-console when YASB's are
    # redirected
    startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES

    command_buffer = ctypes.create_unicode_buffer(command)
    process = PROCESS_INFORMATION()
    if not kernel32.CreateProcessW(
        None, command_buffer, None, None, False, EXTENDED_STARTUPINFO_PRESENT, None, None, ctypes.byref(startup),
        ctypes.byref(process),
    ):  # fmt: skip
        kernel32.ClosePseudoConsole(console)
        kernel32.CloseHandle(out_read)
        kernel32.CloseHandle(in_write)
        kernel32.DeleteProcThreadAttributeList(ctypes.byref(attributes))
        return None

    chunks: list[bytes] = []

    def read() -> None:
        buffer = (ctypes.c_char * 4096)()
        count = ctypes.wintypes.DWORD()
        while kernel32.ReadFile(out_read, buffer, 4096, ctypes.byref(count), None) and count.value:
            chunks.append(buffer.raw[: count.value])

    reader = threading.Thread(target=read, daemon=True)
    reader_started = False
    process_done = False
    timed_out = False
    wait_failed = False
    exit_code = ctypes.wintypes.DWORD(0)
    exit_code_ok = True
    reader_stuck = False
    try:
        reader.start()
        reader_started = True
        wait_result = kernel32.WaitForSingleObject(process.hProcess, timeout_s * 1000)
        timed_out = wait_result == WAIT_TIMEOUT
        wait_failed = wait_result != WAIT_OBJECT_0
        if wait_failed:
            kernel32.TerminateProcess(process.hProcess, 1)
            kernel32.WaitForSingleObject(process.hProcess, 5000)
        else:
            get_exit_code = getattr(kernel32, "GetExitCodeProcess", None)
            if get_exit_code is not None:
                exit_code_ok = bool(get_exit_code(process.hProcess, ctypes.byref(exit_code)))
        process_done = True
    finally:
        if not process_done:
            kernel32.TerminateProcess(process.hProcess, 1)
            kernel32.WaitForSingleObject(process.hProcess, 5000)
        kernel32.CloseHandle(process.hProcess)
        kernel32.CloseHandle(process.hThread)
        kernel32.ClosePseudoConsole(console)
        kernel32.CloseHandle(in_write)
        if reader_started:
            reader.join(timeout=5)
            if reader.is_alive():
                kernel32.CancelIoEx(out_read, None)
                reader.join(timeout=5)
            reader_stuck = reader.is_alive()
        if not reader_stuck:
            kernel32.CloseHandle(out_read)
        kernel32.DeleteProcThreadAttributeList(ctypes.byref(attributes))

    if timed_out:
        raise RuntimeError("winget timed out")
    if wait_failed:
        raise RuntimeError("Could not wait for winget.")
    if not exit_code_ok:
        raise RuntimeError("Could not read winget exit code.")
    if exit_code.value not in _WINGET_OK_EXIT_CODES:
        raise RuntimeError(f"winget failed (exit code 0x{exit_code.value:08X}).")
    if reader_stuck:
        raise RuntimeError("winget output stream did not close.")

    text = _ESCAPES.sub("", b"".join(chunks).decode("utf-8", errors="replace"))
    # A carriage return writes over the line from its start, as the progress spinner does
    lines: list[str] = []
    for line in text.split("\n"):
        shown = ""
        for part in line.split("\r"):
            if part:
                shown = part + shown[len(part) :]
        lines.append(shown)
    return "\n".join(lines)


def _char_width(char: str) -> int:
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _display_width(text: str) -> int:
    return sum(_char_width(char) for char in text)


def _column_starts(header: str) -> list[int]:
    """Where each column header starts, in terminal display columns.

    Columns in winget tables are separated by two or more spaces so multi-word
    localized headers (e.g. ``Available Version``) stay in a single column.
    Falls back to single-space splitting when fewer than 5 multi-space columns
    are found (e.g. tight console widths where ``Available Source`` uses 1 space).
    """

    def find(min_spaces: int) -> list[int]:
        starts: list[int] = []
        column = 0
        space_run = min_spaces
        for char in header:
            if char == " ":
                space_run += 1
            else:
                if space_run >= min_spaces:
                    starts.append(column)
                space_run = 0
            column += _char_width(char)
        return starts

    starts = find(2)
    return starts if len(starts) >= 5 else find(1)


def _slice_columns(line: str, starts: list[int]) -> list[str]:
    """Slices a table row using terminal display-cell offsets so wide CJK names never shift later columns."""
    cells: list[tuple[int, str]] = []
    column = 0
    for char in line:
        cells.append((column, char))
        column += _char_width(char)
    values: list[str] = []
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else None
        raw = "".join(char for pos, char in cells if pos >= start and (end is None or pos < end)).strip()
        values.append(raw)
    return values


def _is_separator_line(line: str) -> bool:
    stripped = line.strip()
    return len(stripped) >= 3 and set(stripped) == {"-"}


def parse_table(output: str) -> list[dict[str, str]]:
    """The packages in winget upgrade's table, each {id, name, installedVersion, availableVersion, origin}.

    A package whose installed version winget does not know is kept, as --include-unknown asks for it; lines without
    an available version, such as the summary under the table, are not packages.
    """
    lines = [line.rstrip("\r") for line in output.split("\n")]
    separator = next((index for index, line in enumerate(lines) if _is_separator_line(line)), -1)
    if separator <= 0:
        return []
    header = lines[separator - 1]
    sep_width = _display_width(lines[separator])
    # The pseudo-console can put the spinner before the header; the columns are at its end
    if _display_width(header) > sep_width > 0:
        excess = _display_width(header) - sep_width
        trimmed = 0
        cut = 0
        while cut < len(header) and trimmed < excess:
            trimmed += _char_width(header[cut])
            cut += 1
        header = header[cut:]
    starts = _column_starts(header)
    if len(starts) < 4:
        return []
    starts = starts[:5]
    fields = ("name", "id", "installedVersion", "availableVersion", "origin")[: len(starts)]

    packages: list[dict[str, str]] = []
    for line in lines[separator + 1 :]:
        # Stop at the end of the first table so a second table (e.g. pinned/explicit-target)
        # is never sliced with the first table's column offsets.
        if _is_separator_line(line):
            break
        if not line.strip():
            if packages:
                break
            continue
        if line.strip().startswith("-") or _display_width(line) <= starts[1]:
            continue
        columns = _slice_columns(line, starts)
        row: dict[str, str] = {}
        for index, field in enumerate(fields):
            raw = columns[index]
            value = (raw.split(" ")[0] if raw else "") if index + 1 == len(fields) else raw
            # winget ends a value it had to cut with an ellipsis
            row[field] = value.removesuffix("...")
        if row["name"] and row["id"] and " " not in row["id"] and any(c.isdigit() for c in row["availableVersion"]):
            row.setdefault("origin", "")
            packages.append(row)
    return packages


def check() -> dict[str, Any]:
    """The packages winget can upgrade, as {updates}; raises RuntimeError with what went wrong."""
    output = _capture(CHECK_COMMAND)
    if output is None:
        raise RuntimeError("Could not run winget.")
    return {"updates": parse_table(output)}


def _validate_package_id(package: str) -> str:
    if not package or package.startswith("-") or any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in package):
        raise ValueError(f"Invalid winget package id: {package!r}")
    return package


def install(ids: list[str]) -> subprocess.Popen[bytes]:
    """Upgrades these packages, by id, in a terminal of their own."""
    commands: list[str] = []
    for package in ids:
        valid_id = _validate_package_id(package)
        commands.append(f"Write-Host {quote('>> Upgrading ' + valid_id)} -ForegroundColor Cyan")
        commands.append(
            f"winget upgrade --id {quote(valid_id)} --exact --accept-source-agreements --accept-package-agreements "
            "--disable-interactivity"
        )
    return open_terminal("YASB: winget updates", commands)
