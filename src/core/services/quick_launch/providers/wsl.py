import logging
import re
import subprocess
import threading
from typing import Any, Literal

from core.services.quick_launch.base_provider import (
    BaseProvider,
    ProviderMenuAction,
    ProviderMenuActionResult,
    ProviderResult,
)
from core.services.quick_launch.providers.resources.icons import (
    ICON_WARNING,
    ICON_WSL,
    ICON_WSL_ONLINE,
    ICON_WSL_RUNNING,
    ICON_WSL_STOPPED,
)

_WSL_EXE = "wsl.exe"
_NO_WINDOW = subprocess.CREATE_NO_WINDOW
_WSL_NOT_INSTALLED_EXIT_CODE = 50
_WSL_TIMEOUT_EXIT_CODE = -2


def _decode(raw: bytes) -> str:
    for enc in ("utf-16", "utf-8", "cp1252"):
        try:
            return raw.decode(enc).strip()
        except UnicodeDecodeError, LookupError:
            continue
    return raw.decode("utf-8", errors="replace").strip()


def _run_wsl(
    *args: str,
    timeout: int = 8,
    cancel_event: threading.Event | None = None,
    active_procs: set[subprocess.Popen[bytes]] | None = None,
    procs_lock: threading.Lock | None = None,
) -> tuple[int, str]:
    """Run wsl.exe with args. Returns (returncode, stdout).

    Returns (-2, "") on timeout, (50, "") if wsl.exe is missing, and (-1, "") on cancellation or other errors.
    """
    if cancel_event is not None and cancel_event.is_set():
        return -1, ""
    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(
            [_WSL_EXE, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=_NO_WINDOW,
        )
        if active_procs is not None:
            if procs_lock is not None:
                with procs_lock:
                    active_procs.add(proc)
            else:
                active_procs.add(proc)
        if cancel_event is not None and cancel_event.is_set():
            proc.kill()
            proc.communicate()
            return -1, ""
        stdout, _ = proc.communicate(timeout=timeout)
        if cancel_event is not None and cancel_event.is_set():
            return -1, ""
        return proc.returncode, _decode(stdout)
    except subprocess.TimeoutExpired:
        if proc is not None:
            try:
                proc.kill()
                proc.communicate()
            except Exception:
                pass
        logging.warning("WSL provider: timed out: %s", args)
        return _WSL_TIMEOUT_EXIT_CODE, ""
    except FileNotFoundError:
        return _WSL_NOT_INSTALLED_EXIT_CODE, ""
    except Exception as exc:
        logging.warning("WSL provider: command failed: %s", exc)
        return -1, ""
    finally:
        if proc is not None and active_procs is not None:
            if procs_lock is not None:
                with procs_lock:
                    active_procs.discard(proc)
            else:
                active_procs.discard(proc)


def _is_wsl_installed(
    *,
    cancel_event: threading.Event | None = None,
    active_procs: set[subprocess.Popen[bytes]] | None = None,
    procs_lock: threading.Lock | None = None,
) -> Literal["ok", "not_installed", "timeout"]:
    """Return tri-state WSL availability: 'ok', 'not_installed', or 'timeout'."""
    returncode, _ = _run_wsl(
        "--status",
        timeout=5,
        cancel_event=cancel_event,
        active_procs=active_procs,
        procs_lock=procs_lock,
    )
    if returncode == _WSL_TIMEOUT_EXIT_CODE:
        return "timeout"
    if returncode == _WSL_NOT_INSTALLED_EXIT_CODE or returncode < 0:
        return "not_installed"
    return "ok"


def _list_installed(
    *,
    cancel_event: threading.Event | None = None,
    active_procs: set[subprocess.Popen[bytes]] | None = None,
    procs_lock: threading.Lock | None = None,
) -> tuple[Literal["ok", "timeout"], list[dict[str, Any]]]:
    """Return (status, installed distros) parsed from `wsl --list --verbose`."""
    returncode, out = _run_wsl(
        "--list",
        "--verbose",
        cancel_event=cancel_event,
        active_procs=active_procs,
        procs_lock=procs_lock,
    )
    if returncode == _WSL_TIMEOUT_EXIT_CODE:
        return "timeout", []
    # Non-zero exit means no distros or WSL error return empty cleanly
    if returncode != 0 or not out:
        return "ok", []
    clean = out.replace("\x00", "")
    lines = [l for l in clean.splitlines() if l.strip()]
    distros: list[dict[str, Any]] = []
    for line in lines[1:]:  # skip header row
        parts = re.split(r"\s{2,}", line.strip())
        if not parts or not parts[0]:
            continue
        name = parts[0]
        is_default = False
        if name.startswith("*"):
            is_default = True
            name = name[1:].strip()
        distros.append(
            {
                "name": name,
                "state": parts[1] if len(parts) > 1 else "Unknown",
                "version": parts[2] if len(parts) > 2 else "",
                "is_default": is_default,
            }
        )
    return "ok", distros


def _list_online(
    *,
    cancel_event: threading.Event | None = None,
    active_procs: set[subprocess.Popen[bytes]] | None = None,
    procs_lock: threading.Lock | None = None,
) -> list[dict[str, Any]]:
    """Return online-installable distros from `wsl --list --online`."""
    returncode, out = _run_wsl(
        "--list",
        "--online",
        timeout=15,
        cancel_event=cancel_event,
        active_procs=active_procs,
        procs_lock=procs_lock,
    )
    if returncode != 0 or not out:
        return []
    clean = out.replace("\x00", "")
    distros: list[dict[str, Any]] = []
    for line in clean.splitlines():
        l = line.strip()
        if not l:
            continue
        # Skip header/instruction lines
        if l.startswith("The following is a list"):
            continue
        if l.startswith("Install using"):
            continue
        if l.upper().startswith("NAME"):
            continue
        parts = re.split(r"\s{2,}", l)
        if not parts or not parts[0]:
            continue
        name = parts[0].strip()
        friendly = parts[1].strip() if len(parts) > 1 else name
        distros.append({"name": name, "friendly": friendly})
    return distros


class WslProvider(BaseProvider):
    """Browse and manage WSL distributions."""

    name = "wsl"
    display_name = "WSL"
    input_placeholder = "Search WSL distributions..."
    icon = ICON_WSL

    def __init__(self, config: dict[str, Any] | None = None):
        super().__init__(config)
        cfg = config or {}
        self._show_online: bool = bool(cfg.get("show_online", True))

        self._lock = threading.Lock()
        self._generation: int = 0
        self._active: bool = False
        self._shutdown: bool = False
        self._shutdown_event = threading.Event()
        self._load_cancel = threading.Event()

        # Data state
        self._installed: list[dict[str, Any]] = []
        self._online: list[dict[str, Any]] = []
        self._load_error: str | None = None

        # Loading and transition state
        self._fetching = False
        self._active_loads = 0
        self._loaded = False
        self._reload_requested = False
        self._pending_cmds: list[tuple[str, ...]] = []
        self._pending: set[str] = set()  # distros currently transitioning (start/stop)
        self._threads: set[threading.Thread] = set()
        self._load_procs: set[subprocess.Popen[bytes]] = set()
        self._cmd_procs: set[subprocess.Popen[bytes]] = set()
        self._trans_procs: set[subprocess.Popen[bytes]] = set()
        self._connect_about_to_quit()

    def _start_load_locked(self) -> threading.Thread | None:
        """Spawn the single background load thread. Caller must hold self._lock."""
        if self._shutdown or self._active_loads > 0:
            return None
        gen = self._generation
        load_cancel = threading.Event()
        self._load_cancel = load_cancel
        self._active_loads = 1
        self._fetching = True
        self._reload_requested = False

        def _do_load() -> None:
            cur_gen = gen
            cur_cancel = load_cancel
            cleaned = False
            should_refresh = False
            try:
                while True:
                    # Run any queued management commands (set-default / unregister) first
                    while True:
                        with self._lock:
                            if self._shutdown:
                                break
                            cmd = self._pending_cmds.pop(0) if self._pending_cmds else None
                        if cmd is None:
                            break
                        _run_wsl(
                            *cmd,
                            cancel_event=self._shutdown_event,
                            active_procs=self._cmd_procs,
                            procs_lock=self._lock,
                        )

                    with self._lock:
                        if self._shutdown:
                            self._active_loads = max(0, self._active_loads - 1)
                            self._fetching = self._active_loads > 0
                            self._threads.discard(threading.current_thread())
                            cleaned = True
                            return
                        if cur_gen != self._generation:
                            if self._reload_requested and self._active:
                                cur_gen = self._generation
                                self._reload_requested = False
                                cur_cancel = threading.Event()
                                self._load_cancel = cur_cancel
                                continue
                            self._active_loads = max(0, self._active_loads - 1)
                            self._fetching = self._active_loads > 0
                            self._threads.discard(threading.current_thread())
                            cleaned = True
                            return

                    installed: list[dict[str, Any]] = []
                    online: list[dict[str, Any]] = []
                    load_error: str | None = None
                    try:
                        status = _is_wsl_installed(
                            cancel_event=cur_cancel,
                            active_procs=self._load_procs,
                            procs_lock=self._lock,
                        )
                        if cur_cancel.is_set() or self._shutdown_event.is_set():
                            pass
                        elif status == "not_installed":
                            load_error = "not_installed"
                        elif status == "timeout":
                            load_error = "timeout"
                        else:
                            list_status, installed = _list_installed(
                                cancel_event=cur_cancel,
                                active_procs=self._load_procs,
                                procs_lock=self._lock,
                            )
                            if cur_cancel.is_set() or self._shutdown_event.is_set():
                                pass
                            elif list_status == "timeout":
                                load_error = "timeout"
                            elif self._show_online:
                                installed_names = {d["name"].lower() for d in installed}
                                raw_online = _list_online(
                                    cancel_event=cur_cancel,
                                    active_procs=self._load_procs,
                                    procs_lock=self._lock,
                                )
                                online = [d for d in raw_online if d["name"].lower() not in installed_names]
                    except Exception as exc:
                        logging.warning("WSL provider: load error: %s", exc)
                        load_error = str(exc)

                    with self._lock:
                        if self._shutdown:
                            self._active_loads = max(0, self._active_loads - 1)
                            self._fetching = self._active_loads > 0
                            self._threads.discard(threading.current_thread())
                            cleaned = True
                            return
                        if self._pending_cmds:
                            cur_gen = self._generation
                            self._reload_requested = False
                            cur_cancel = threading.Event()
                            self._load_cancel = cur_cancel
                            continue
                        if cur_gen == self._generation and self._active and not cur_cancel.is_set():
                            self._installed = installed
                            self._online = online
                            self._load_error = load_error
                            self._loaded = True
                            self._reload_requested = False
                            self._active_loads = max(0, self._active_loads - 1)
                            self._fetching = self._active_loads > 0
                            self._threads.discard(threading.current_thread())
                            cleaned = True
                            should_refresh = True
                            break
                        if self._reload_requested and self._active:
                            cur_gen = self._generation
                            self._reload_requested = False
                            cur_cancel = threading.Event()
                            self._load_cancel = cur_cancel
                            continue
                        self._active_loads = max(0, self._active_loads - 1)
                        self._fetching = self._active_loads > 0
                        self._threads.discard(threading.current_thread())
                        cleaned = True
                        should_refresh = False
                        break
            finally:
                if not cleaned:
                    with self._lock:
                        self._active_loads = max(0, self._active_loads - 1)
                        self._fetching = self._active_loads > 0
                        self._threads.discard(threading.current_thread())
            if should_refresh:
                self._emit_refresh()

        thread = threading.Thread(target=_do_load, daemon=True)
        self._threads.add(thread)
        return thread

    def _fetch_in_background(self) -> None:
        """Start the single background load thread if none is active."""
        with self._lock:
            thread = self._start_load_locked()
        if thread is not None:
            thread.start()

    def on_deactivate(self) -> None:
        with self._lock:
            self._active = False
            self._generation += 1
            self._loaded = False
            self._reload_requested = False
            self._installed = []
            self._online = []
            self._load_error = None
            self._load_cancel.set()
            procs = list(self._load_procs)
        for proc in procs:
            try:
                proc.kill()
            except Exception:
                pass

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown = True
            self._active = False
            self._generation += 1
            self._loaded = False
            self._reload_requested = False
            self._pending_cmds.clear()
            self._installed = []
            self._online = []
            self._load_error = None
            self.request_refresh = None
            self._shutdown_event.set()
            self._load_cancel.set()
            procs = list(self._load_procs) + list(self._cmd_procs) + list(self._trans_procs)
            threads = list(self._threads)
        self._disconnect_about_to_quit()
        for proc in procs:
            try:
                proc.kill()
            except Exception:
                pass
        current = threading.current_thread()
        for thread in threads:
            if thread is not current and thread.is_alive():
                thread.join(timeout=2.0)

    def _emit_refresh(self) -> None:
        with self._lock:
            if self._shutdown:
                return
            cb = self.request_refresh
        if cb:
            try:
                cb()
            except Exception:
                pass

    @staticmethod
    def _open_terminal(*cmd: str) -> None:
        """Open a new terminal window."""
        try:
            subprocess.Popen(["wt.exe", *cmd])
        except FileNotFoundError:
            try:
                subprocess.Popen(["cmd.exe", "/k", *cmd], creationflags=subprocess.CREATE_NEW_CONSOLE)
            except Exception as exc:
                logging.warning("WSL provider: open_terminal failed: %s", exc)
        except Exception as exc:
            logging.warning("WSL provider: open_terminal failed: %s", exc)

    def get_results(self, text: str, **kwargs: Any) -> list[ProviderResult]:
        cancel_event = kwargs.get("cancel_event")
        if cancel_event and cancel_event.is_set():
            return []

        thread_to_start: threading.Thread | None = None
        with self._lock:
            if self._shutdown:
                return []
            self._active = True
            if not self._loaded:
                if not self._fetching:
                    thread_to_start = self._start_load_locked()
                else:
                    self._reload_requested = True
                loading = True
                load_error = None
                installed_all: list[dict[str, Any]] = []
                online_all: list[dict[str, Any]] = []
                pending_snapshot: set[str] = set()
            else:
                loading = False
                load_error = self._load_error
                installed_all = [dict(d) for d in self._installed]
                online_all = [dict(d) for d in self._online]
                pending_snapshot = set(self._pending)

        if thread_to_start is not None:
            thread_to_start.start()

        if loading:
            return [
                ProviderResult(
                    title="Loading WSL distributions...",
                    description="Please wait",
                    icon_path=ICON_WSL,
                    provider=self.name,
                    is_loading=True,
                )
            ]

        # WSL not installed on this machine
        if load_error == "not_installed":
            return [
                ProviderResult(
                    title="WSL is not installed",
                    description="Press Enter to run: wsl --install",
                    icon_path=ICON_WARNING,
                    provider=self.name,
                    action_data={"action": "wsl_install"},
                )
            ]

        # Commands timed out (WSL installed but not responding)
        if load_error == "timeout":
            return [
                ProviderResult(
                    title="WSL timed out",
                    description="WSL is installed but not responding",
                    icon_path=ICON_WARNING,
                    provider=self.name,
                )
            ]

        # Generic error
        if load_error:
            return [
                ProviderResult(
                    title="WSL error",
                    description=load_error,
                    icon_path=ICON_WARNING,
                    provider=self.name,
                )
            ]

        query = self.get_query_text(text).strip().lower()
        results: list[ProviderResult] = []

        installed = installed_all
        if query:
            installed = [d for d in installed if query in d["name"].lower()]

        if installed_all:
            results.append(ProviderResult(title="Installed Distributions", provider=self.name, is_separator=True))

        for d in installed:
            state = d["state"]
            is_running = state.lower() == "running"
            is_pending = d["name"] in pending_snapshot
            version_part = f" · WSL{d['version']}" if d["version"] else ""
            badge = " · Default" if d["is_default"] else ""
            enter_hint = "Stop" if is_running else "Start"
            results.append(
                ProviderResult(
                    title=d["name"],
                    description=f"{state}{version_part}{badge} · Enter to {enter_hint}",
                    icon_path=ICON_WSL_RUNNING if is_running else ICON_WSL_STOPPED,
                    provider=self.name,
                    id=f"installed:{d['name']}",
                    is_loading=is_pending,
                    action_data={
                        "action": "toggle",
                        "name": d["name"],
                        "state": state,
                        "is_default": d["is_default"],
                    },
                )
            )

        if not installed_all and not query:
            results.append(
                ProviderResult(
                    title="No distributions installed",
                    description="Install one from the list below",
                    icon_path=ICON_WSL,
                    provider=self.name,
                )
            )

        if self._show_online:
            online = online_all
            if query:
                online = [d for d in online if query in d["name"].lower() or query in d["friendly"].lower()]
            if online:
                results.append(ProviderResult(title="Available Online", provider=self.name, is_separator=True))
                for d in online:
                    results.append(
                        ProviderResult(
                            title=d["name"],
                            description=d["friendly"],
                            icon_path=ICON_WSL_ONLINE,
                            provider=self.name,
                            id=f"online:{d['name']}",
                            action_data={"action": "install", "name": d["name"]},
                        )
                    )

        if not results or all(r.is_separator for r in results):
            return [
                ProviderResult(
                    title="No WSL distributions found",
                    description="Try a different search term",
                    icon_path=ICON_WSL,
                    provider=self.name,
                )
            ]

        return results

    def execute(self, result: ProviderResult) -> bool | None:
        action = result.action_data.get("action")
        name = result.action_data.get("name", "")
        if action == "wsl_install":
            self._run_wsl_install()
            return True
        if action == "toggle":
            state = result.action_data.get("state", "").lower()
            if state == "running":
                self._transition_distro(name, ("--terminate", name), "Stopped")
            else:
                self._transition_distro(
                    name, ("-d", name, "-e", "sh", "-c", "nohup sleep infinity > /dev/null 2>&1 &"), "Running"
                )
            return None
        if action == "install":
            self._install_distro(name)
            return True
        return None

    def get_context_menu_actions(self, result: ProviderResult) -> list[ProviderMenuAction]:
        if result.action_data.get("action") != "toggle":
            return []
        state = result.action_data.get("state", "").lower()
        is_default = result.action_data.get("is_default", False)
        actions: list[ProviderMenuAction] = []
        if state == "running":
            actions.append(ProviderMenuAction(id="open_shell", label="Open shell"))
            actions.append(ProviderMenuAction(id="stop", label="Stop", separator_before=True))
        else:
            actions.append(ProviderMenuAction(id="start", label="Start"))
            actions.append(ProviderMenuAction(id="open_shell", label="Open shell"))
        if not is_default:
            actions.append(ProviderMenuAction(id="set_default", label="Set as default", separator_before=True))
        actions.append(
            ProviderMenuAction(id="unregister", label="Unregister (remove) distribution", separator_before=True)
        )
        return actions

    def execute_context_menu_action(self, action_id: str, result: ProviderResult) -> ProviderMenuActionResult:
        name = result.action_data.get("name", "")
        if action_id == "open_shell":
            self._launch_distro(name)
            return ProviderMenuActionResult(close_popup=True)
        if action_id == "start":
            self._transition_distro(
                name, ("-d", name, "-e", "sh", "-c", "nohup sleep infinity > /dev/null 2>&1 &"), "Running"
            )
            return ProviderMenuActionResult()
        if action_id == "stop":
            self._transition_distro(name, ("--terminate", name), "Stopped")
            return ProviderMenuActionResult()
        if action_id == "set_default":
            self._run_cmd_then_reload("--set-default", name)
            return ProviderMenuActionResult(refresh_results=True)
        if action_id == "unregister":
            self._run_cmd_then_reload("--unregister", name)
            return ProviderMenuActionResult(refresh_results=True)
        return ProviderMenuActionResult()

    def _run_wsl_install(self) -> None:
        """Open a new terminal and run wsl --install."""
        self._open_terminal("cmd.exe", "/k", "wsl --install")

    def _launch_distro(self, name: str) -> None:
        self._open_terminal("wsl.exe", "-d", name)

    def _install_distro(self, name: str) -> None:
        self._open_terminal("cmd.exe", "/k", f"wsl.exe --install -d {name}")

    def _run_cmd_then_reload(self, *wsl_args: str) -> None:
        """Run a wsl command (set-default, unregister) then do a full reload on the single loader thread."""
        with self._lock:
            if self._shutdown:
                return
            self._loaded = False
            self._generation += 1
            self._pending_cmds.append(wsl_args)
            self._reload_requested = True
            self._load_cancel.set()
            procs = list(self._load_procs)
            thread = self._start_load_locked()
        for proc in procs:
            try:
                proc.kill()
            except Exception:
                pass
        if thread is not None:
            thread.start()

    def _transition_distro(self, name: str, wsl_args: tuple[str, ...], new_state: str) -> None:
        """Run a wsl command for one distro, show per-row loader, update state in-place on success."""
        with self._lock:
            if self._shutdown or not name or name in self._pending:
                return
            self._pending.add(name)
            gen = self._generation

            def _do() -> None:
                try:
                    returncode, _ = _run_wsl(
                        *wsl_args,
                        timeout=15,
                        cancel_event=self._shutdown_event,
                        active_procs=self._trans_procs,
                        procs_lock=self._lock,
                    )
                    if returncode == 0:
                        with self._lock:
                            if not self._shutdown and gen == self._generation:
                                self._installed = [
                                    {**d, "state": new_state} if d["name"] == name else d for d in self._installed
                                ]
                except Exception as exc:
                    logging.warning("WSL provider: transition failed for %s: %s", name, exc)
                finally:
                    with self._lock:
                        self._pending.discard(name)
                        self._threads.discard(threading.current_thread())
                        should_refresh = not self._shutdown and self._active
                    if should_refresh:
                        self._emit_refresh()

            thread = threading.Thread(target=_do, daemon=True)
            self._threads.add(thread)

        self._emit_refresh()  # show spinner
        thread.start()
