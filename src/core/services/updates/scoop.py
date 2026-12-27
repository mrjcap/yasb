"""Scoop's upgradable apps.

scoop update refreshes the buckets, then scoop status prints a table of apps with newer versions. The table is read
by its dashed line under the titles, as a title can be more than one word.
"""

import contextlib
import ctypes
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from core.services.updates.terminal import open_terminal, quote
from core.utils.win32.bindings.kernel32 import (
    AssignProcessToJobObject,
    CloseHandle,
    CreateJobObject,
    OpenProcess,
    SetInformationJobObject,
)
from core.utils.win32.constants import (
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    PROCESS_SET_QUOTA,
    PROCESS_TERMINATE,
    JobObjectExtendedLimitInformation,
)
from core.utils.win32.structs import JOBOBJECT_EXTENDED_LIMIT_INFORMATION

NAME = "Scoop"
TIMEOUT_S = 120

_COLOURS = re.compile(r"\x1b\[[0-9;]*m")
_VALID_SCOOP_APP = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+@/-]*$")
_SKIPPED_INFO_TOKENS = ("held", "failed", "removed")
_STDLIB_SUBPROCESS_RUN = subprocess.run


def _create_kill_on_close_job() -> int | None:
    job = CreateJobObject(None, None)
    if not job:
        return None
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not SetInformationJobObject(
        job,
        JobObjectExtendedLimitInformation,
        ctypes.byref(info),
        ctypes.sizeof(info),
    ):
        CloseHandle(job)
        return None
    return int(job)


def _assign_pid_to_job(job: int, pid: int) -> bool:
    handle = OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid)
    if not handle:
        return False
    try:
        return AssignProcessToJobObject(job, handle)
    finally:
        CloseHandle(handle)


def _kill_process_tree(pid: int) -> None:
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        _STDLIB_SUBPROCESS_RUN(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )


def _run_process_tree(cmd: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
    """Runs cmd under a kill-on-close Job Object so timeout kills grandchildren and unblocks pipes immediately."""
    job = _create_kill_on_close_job()
    assigned = False
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            shell=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if job is not None:
            assigned = _assign_pid_to_job(job, proc.pid)
        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            # Closing the job terminates the entire process tree (cmd.exe -> powershell.exe -> git.exe)
            if job is not None:
                CloseHandle(job)
                job = None
            if not assigned or proc.poll() is None:
                _kill_process_tree(proc.pid)
                with contextlib.suppress(OSError):
                    proc.kill()
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        with contextlib.suppress(OSError):
                            stream.close()
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    proc.wait(timeout=2)
            raise
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
    finally:
        if job is not None:
            CloseHandle(job)


def executable() -> str | None:
    """Scoop's command: on the PATH, or in Scoop's own folder when it was installed after YASB started."""
    if found := shutil.which("scoop"):
        return found
    shim = Path(os.environ.get("SCOOP") or Path.home() / "scoop") / "shims" / "scoop.cmd"
    return str(shim) if shim.is_file() else None


def installed() -> bool:
    return executable() is not None


def _run(*arguments: str) -> str:
    # scoop is a PowerShell script behind a .cmd shim, so it runs through the shell
    cmd = [executable() or "scoop", *arguments]
    if subprocess.run is not _STDLIB_SUBPROCESS_RUN:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            shell=True,
            timeout=TIMEOUT_S,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    else:
        completed = _run_process_tree(cmd, TIMEOUT_S)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        command = " ".join(("scoop", *arguments))
        message = f"{command} failed (exit code {completed.returncode})"
        if detail:
            first_line = detail.splitlines()[0].strip()
            if first_line:
                message = f"{message}: {first_line}"
        raise RuntimeError(message)
    return completed.stdout


def parse_table(output: str) -> list[dict[str, str]]:
    """The apps in scoop status's table, each {id, name, installedVersion, availableVersion, info}, without held ones."""
    lines = [line.rstrip("\r") for line in _COLOURS.sub("", output).split("\n")]
    separator = next((index for index, line in enumerate(lines) if line.startswith("----")), -1)
    if separator < 0:
        return []
    dashes = lines[separator]
    starts = [index for index, char in enumerate(dashes) if char == "-" and (index == 0 or dashes[index - 1] != "-")]
    fields = ("name", "installedVersion", "availableVersion", "missingDependencies", "info")[: len(starts)]

    apps: list[dict[str, str]] = []
    saw_rows = False
    for line in lines[separator + 1 :]:
        if not line.strip():
            if saw_rows:
                break
            continue
        if line.strip().startswith("-") or len(line) <= starts[0]:
            continue
        saw_rows = True
        row = {
            field: line[starts[index] : starts[index + 1] if index + 1 < len(fields) else None].strip()
            for index, field in enumerate(fields)
        }
        name = row.get("name", "")
        installed_version = row.get("installedVersion", "")
        available_version = row.get("availableVersion", "")
        info = row.get("info", "")
        info_lower = info.lower()
        if (
            name
            and " " not in name
            and available_version
            and available_version != installed_version
            and not any(token in info_lower for token in _SKIPPED_INFO_TOKENS)
        ):
            apps.append(
                {
                    "id": name,
                    "name": name,
                    "installedVersion": installed_version,
                    "availableVersion": available_version,
                    "info": info,
                }
            )
    return apps


def check() -> dict[str, Any]:
    """The apps Scoop can update, as {updates}; raises RuntimeError with what went wrong."""
    try:
        _run("update")
        return {"updates": parse_table(_run("status"))}
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"Scoop took longer than {TIMEOUT_S // 60} minutes to answer.") from error
    except OSError as error:
        raise RuntimeError("Could not run Scoop.") from error


def _validate_app_name(app: str) -> str:
    if not _VALID_SCOOP_APP.fullmatch(app) or ".." in app:
        raise ValueError(f"Invalid Scoop app name: {app!r}")
    return app


def install(ids: list[str]) -> subprocess.Popen[bytes]:
    """Updates these apps, by name, in a terminal of their own."""
    commands: list[str] = []
    for app in ids:
        valid_app = _validate_app_name(app)
        commands.append(f"Write-Host {quote('>> Updating ' + valid_app)} -ForegroundColor Cyan")
        commands.append(f"& {quote(executable() or 'scoop')} update {quote(valid_app)}")
    return open_terminal("YASB: Scoop updates", commands)
