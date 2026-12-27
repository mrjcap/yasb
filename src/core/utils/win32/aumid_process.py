"""
Lookup process executable name from an AppUserModelID (AUMID).
"""

import os
import threading
import time

from core.utils.win32.aumid import get_aumid_for_process, get_pid_for_window_aumid
from core.utils.win32.bindings.kernel32 import snapshot_processes
from core.utils.win32.bindings.ole32 import create_dispatch
from core.utils.win32.utils import get_process_path

# AUMID -> (app_display_name, process_exe); negative results cached too.
_shell_app_cache: dict[str, tuple[str | None, str | None]] = {}

_POS_TTL_S = 60.0
_NEG_TTL_S = 5.0
_PROCESS_CACHE_MAX = 512
_process_cache_lock = threading.Lock()
_process_name_cache: dict[str, tuple[str | None, float]] = {}
_process_cache_fns: tuple[object, ...] | None = None


def clear_aumid_process_cache() -> None:
    """Clear the cached AUMID -> process name lookups."""
    global _process_cache_fns
    with _process_cache_lock:
        _process_name_cache.clear()
        _process_cache_fns = None


def resolve_shell_app(aumid: str) -> tuple[str | None, str | None]:
    """Resolve AUMID via shell:AppsFolder to (app display name, process exe).

    One ParseName: item.Name + System.Link.TargetParsingPath. Cached.
    """
    if not aumid:
        return None, None

    cached = _shell_app_cache.get(aumid)
    if cached is not None:
        return cached

    display_name: str | None = None
    process_exe: str | None = None
    try:
        folder = create_dispatch("Shell.Application").NameSpace("shell:AppsFolder")
        item = folder.ParseName(aumid) if folder else None
        if item:
            raw_name = item.Name
            if raw_name:
                display_name = str(raw_name).strip() or None
            target = item.ExtendedProperty("System.Link.TargetParsingPath")
            if target:
                process_exe = os.path.basename(str(target)) or None
    except Exception:
        pass

    _shell_app_cache[aumid] = (display_name, process_exe)
    return display_name, process_exe


def _resolve_process_name_uncached(aumid: str) -> str | None:
    # Check visible windows' property stores first (~1 ms) before scanning every OS process.
    pid = get_pid_for_window_aumid(aumid, check_process=False)
    if pid:
        path = get_process_path(pid)
        if path:
            return os.path.basename(path)

    processes = list(snapshot_processes())
    if pid:
        for process in processes:
            if process.pid == pid and process.exe:
                return os.path.basename(process.exe)

    for process in processes:
        if get_aumid_for_process(process.pid) == aumid:
            name = os.path.basename(process.exe)
            # Edge PWA host process
            if name.lower() == "pwahelper.exe":
                return "msedge.exe"
            return name

    _, process_exe = resolve_shell_app(aumid)
    return process_exe


def get_process_name_for_aumid(aumid: str) -> str | None:
    """Resolve AUMID -> exe name the way Windows associates apps with processes.

    1. SMTC sometimes uses the exe name as the AUMID
    2. Cached positive/negative TTL lookup & cached shell AppsFolder exe
    3. Window PKEY_AppUserModel_ID == aumid -> that window's process
    4. GetApplicationUserModelId(process) == aumid (single reused snapshot)
    5. shell AppsFolder TargetParsingPath (when process/window AUMID missing)
    """
    if not aumid:
        return None

    if aumid.lower().endswith(".exe"):
        return os.path.basename(aumid)

    global _process_cache_fns
    fns = (snapshot_processes, get_aumid_for_process, get_pid_for_window_aumid, get_process_path, resolve_shell_app)
    now = time.monotonic()

    with _process_cache_lock:
        if _process_cache_fns != fns:
            _process_name_cache.clear()
            _process_cache_fns = fns
        else:
            cached_entry = _process_name_cache.get(aumid)
            if cached_entry is not None and now < cached_entry[1]:
                return cached_entry[0]

    cached_shell = _shell_app_cache.get(aumid)
    if cached_shell is not None and cached_shell[1]:
        return cached_shell[1]

    result = _resolve_process_name_uncached(aumid)
    expires = now + (_POS_TTL_S if result is not None else _NEG_TTL_S)
    with _process_cache_lock:
        if _process_cache_fns == fns:
            if len(_process_name_cache) >= _PROCESS_CACHE_MAX:
                _process_name_cache.clear()
            _process_name_cache[aumid] = (result, expires)
    return result
