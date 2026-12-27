import contextlib
import logging
import sys
import time

from core.utils.win32.bindings.kernel32 import (
    CloseHandle,
    CreateEvent,
    CreateMutex,
    GetLastError,
    OpenMutex,
    SetEvent,
    WaitForSingleObject,
)
from core.utils.win32.constants import ERROR_ALREADY_EXISTS, SYNCHRONIZE, WAIT_OBJECT_0

BAR_MUTEX_NAME = "yasb_reborn"


def reload_timeout_event_name(name: str = BAR_MUTEX_NAME) -> str:
    return f"{name}_reload_timeout"


def reload_exiting_event_name(name: str = BAR_MUTEX_NAME) -> str:
    return f"{name}_reload_exiting"


def signal_named_event(event_name: str) -> None:
    handle = CreateEvent(None, True, False, event_name)
    if handle:
        try:
            SetEvent(handle)
        finally:
            CloseHandle(handle)


def is_named_event_set(event_name: str) -> bool:
    handle = CreateEvent(None, True, False, event_name)
    if not handle:
        return False
    try:
        return WaitForSingleObject(handle, 0) == WAIT_OBJECT_0
    finally:
        CloseHandle(handle)


@contextlib.contextmanager
def single_instance_lock(name: str = BAR_MUTEX_NAME):
    """Hold a named mutex so only one YASB instance runs at a time."""

    restart_wait = "--restart-wait" in sys.argv
    deadline = time.monotonic() + (10.0 if restart_wait else 0.0)
    extended_for_exit = False
    waiting = False

    while True:
        mutex = CreateMutex(None, False, name)
        if not mutex:
            logging.error("Failed to create mutex.")
            sys.exit(1)
        if GetLastError() != ERROR_ALREADY_EXISTS:
            break

        CloseHandle(mutex)
        if time.monotonic() >= deadline:
            if restart_wait and not extended_for_exit:
                if is_named_event_set(reload_exiting_event_name(name)):
                    extended_for_exit = True
                    deadline = time.monotonic() + 10.0
                    time.sleep(0.25)
                    continue
                signal_named_event(reload_timeout_event_name(name))
                if is_named_event_set(reload_exiting_event_name(name)):
                    extended_for_exit = True
                    deadline = time.monotonic() + 10.0
                    time.sleep(0.25)
                    continue
            elif restart_wait:
                signal_named_event(reload_timeout_event_name(name))
            logging.error(
                "Timeout waiting for previous instance. Aborting start."
                if waiting
                else "Another instance of the YASB is already running."
            )
            sys.exit(1)
        if not waiting:
            logging.info("Waiting for previous YASB instance to exit...")
            waiting = True
        time.sleep(0.25)

    if waiting:
        logging.info("Previous instance exited, continuing startup.")

    # Windows closes the handle once this process has exited; closing it earlier would let a waiting
    # instance start while this one is still shutting down.
    yield mutex


def wait_for_bar_exit(timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        handle = OpenMutex(SYNCHRONIZE, False, BAR_MUTEX_NAME)
        if not handle:
            return True
        CloseHandle(handle)
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
