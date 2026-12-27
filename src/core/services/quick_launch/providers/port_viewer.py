import ctypes
import logging
import socket
import subprocess
import threading
import time
from ctypes import byref, wintypes
from dataclasses import dataclass
from typing import Any

from PyQt6.QtGui import QGuiApplication

from core.services.quick_launch.base_provider import BaseProvider, ProviderResult
from core.services.quick_launch.providers.resources.icons import ICON_PORT
from core.utils.icons.service import ProcessIcon
from core.utils.process import terminate_process
from core.utils.win32.bindings.iphlpapi import iphlpapi
from core.utils.win32.bindings.kernel32 import snapshot_processes
from core.utils.win32.constants import (
    AF_INET,
    AF_INET6,
    ERROR_INSUFFICIENT_BUFFER,
    TCP_TABLE_OWNER_PID_ALL,
    UDP_TABLE_OWNER_PID,
)
from core.utils.win32.structs import (
    MIB_TCP6ROW_OWNER_PID,
    MIB_TCPROW_OWNER_PID,
    MIB_UDP6ROW_OWNER_PID,
    MIB_UDPROW_OWNER_PID,
)

_NETSTAT_TIMEOUT = 5.0
_SNAPSHOT_TTL = 2.0
_DEFAULT_SUBPROCESS_RUN: Any = subprocess.run

_TCP_STATES: dict[int, str] = {
    1: "CLOSED",
    2: "LISTENING",
    3: "SYN_SENT",
    4: "SYN_RECEIVED",
    5: "ESTABLISHED",
    6: "FIN_WAIT_1",
    7: "FIN_WAIT_2",
    8: "CLOSE_WAIT",
    9: "CLOSING",
    10: "LAST_ACK",
    11: "TIME_WAIT",
    12: "DELETE_TCB",
}


def _net_port(raw_port: int) -> int:
    return socket.ntohs(raw_port & 0xFFFF)


def _ipv4_str(raw_addr: int) -> str:
    return socket.inet_ntop(socket.AF_INET, raw_addr.to_bytes(4, "little"))


def _ipv6_str(raw_addr: Any) -> str:
    return f"[{socket.inet_ntop(socket.AF_INET6, bytes(raw_addr))}]"


def _read_table(fn: Any, af: int, table_class: int, row_cls: type[ctypes.Structure]) -> list[Any]:
    size = wintypes.DWORD(65536)
    for _ in range(3):
        buf = ctypes.create_string_buffer(size.value)
        rc = int(fn(buf, byref(size), False, af, table_class, 0))
        if rc == 0:
            count = wintypes.DWORD.from_buffer(buf, 0).value
            if count == 0:
                return []
            return list((row_cls * count).from_buffer(buf, 4))
        if rc != ERROR_INSUFFICIENT_BUFFER:
            return []
    return []


def _read_iphlpapi_ports() -> list[_NetstatEntry] | None:
    """Read TCP/UDP IPv4/IPv6 owner-PID tables directly via iphlpapi.dll (~0.8 ms vs ~37 ms netstat)."""
    try:
        entries: list[_NetstatEntry] = []
        for row in _read_table(iphlpapi.GetExtendedTcpTable, AF_INET, TCP_TABLE_OWNER_PID_ALL, MIB_TCPROW_OWNER_PID):
            lport = _net_port(row.dwLocalPort)
            rport = _net_port(row.dwRemotePort)
            state = _TCP_STATES.get(row.dwState, "")
            entries.append(
                _NetstatEntry(
                    protocol="tcp",
                    local=f"{_ipv4_str(row.dwLocalAddr)}:{lport}",
                    local_port=lport,
                    foreign=f"{_ipv4_str(row.dwRemoteAddr)}:{rport}",
                    foreign_port=rport,
                    state=state,
                    pid=int(row.dwOwningPid),
                )
            )
        for row in _read_table(iphlpapi.GetExtendedTcpTable, AF_INET6, TCP_TABLE_OWNER_PID_ALL, MIB_TCP6ROW_OWNER_PID):
            lport = _net_port(row.dwLocalPort)
            rport = _net_port(row.dwRemotePort)
            state = _TCP_STATES.get(row.dwState, "")
            entries.append(
                _NetstatEntry(
                    protocol="tcp",
                    local=f"{_ipv6_str(row.ucLocalAddr)}:{lport}",
                    local_port=lport,
                    foreign=f"{_ipv6_str(row.ucRemoteAddr)}:{rport}",
                    foreign_port=rport,
                    state=state,
                    pid=int(row.dwOwningPid),
                )
            )
        for row in _read_table(iphlpapi.GetExtendedUdpTable, AF_INET, UDP_TABLE_OWNER_PID, MIB_UDPROW_OWNER_PID):
            lport = _net_port(row.dwLocalPort)
            entries.append(
                _NetstatEntry(
                    protocol="udp",
                    local=f"{_ipv4_str(row.dwLocalAddr)}:{lport}",
                    local_port=lport,
                    foreign="*:*",
                    foreign_port=None,
                    state="",
                    pid=int(row.dwOwningPid),
                )
            )
        for row in _read_table(iphlpapi.GetExtendedUdpTable, AF_INET6, UDP_TABLE_OWNER_PID, MIB_UDP6ROW_OWNER_PID):
            lport = _net_port(row.dwLocalPort)
            entries.append(
                _NetstatEntry(
                    protocol="udp",
                    local=f"{_ipv6_str(row.ucLocalAddr)}:{lport}",
                    local_port=lport,
                    foreign="*:*",
                    foreign_port=None,
                    state="",
                    pid=int(row.dwOwningPid),
                )
            )
        return entries
    except Exception:
        return None


@dataclass(frozen=True)
class _NetstatEntry:
    protocol: str  # tcp/udp
    local: str
    local_port: int | None
    foreign: str
    foreign_port: int | None
    state: str
    pid: int | None


def _parse_host_port(endpoint: str) -> tuple[str, int | None]:
    endpoint = endpoint.strip()
    if not endpoint:
        return "", None
    # netstat uses [ipv6]:port for IPv6.
    if endpoint.startswith("[") and "]:" in endpoint:
        try:
            host, port_str = endpoint.rsplit(":", 1)
            return host, int(port_str)
        except Exception:
            return endpoint, None
    # IPv4 and wildcard: 0.0.0.0:80
    if ":" in endpoint:
        try:
            host, port_str = endpoint.rsplit(":", 1)
            return host, int(port_str)
        except Exception:
            return endpoint, None
    return endpoint, None


def _read_netstat(timeout: float = _NETSTAT_TIMEOUT) -> list[_NetstatEntry]:
    """Read TCP/UDP ports via iphlpapi.dll, falling back to `netstat -ano`."""
    if subprocess.run is _DEFAULT_SUBPROCESS_RUN:
        native_entries = _read_iphlpapi_ports()
        if native_entries is not None:
            return native_entries

    try:
        proc = subprocess.run(
            ["netstat", "-ano"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if proc.returncode != 0 and not proc.stdout:
            return []
        out = proc.stdout
    except subprocess.TimeoutExpired:
        logging.warning("Port Viewer: netstat timed out after %.1fs", timeout)
        return []
    except Exception as e:
        logging.warning("Port Viewer: netstat failed: %s", e)
        return []

    entries: list[_NetstatEntry] = []
    for raw in out.splitlines():
        line = raw.strip()
        if not line:
            continue
        if not (line.startswith("TCP") or line.startswith("UDP")):
            continue
        parts = line.split()
        if len(parts) < 4:
            continue

        proto = parts[0].lower()
        if proto == "tcp":
            # TCP local foreign state pid
            if len(parts) < 5:
                continue
            local = parts[1]
            foreign = parts[2]
            state = parts[3]
            pid_str = parts[4]
        else:
            # UDP local foreign pid
            local = parts[1]
            foreign = parts[2]
            state = ""
            pid_str = parts[3]

        _host, port = _parse_host_port(local)
        _f_host, f_port = _parse_host_port(foreign)
        try:
            pid = int(pid_str)
        except Exception:
            pid = None

        entries.append(
            _NetstatEntry(
                protocol=proto,
                local=local,
                local_port=port,
                foreign=foreign,
                foreign_port=f_port,
                state=state,
                pid=pid,
            )
        )

    return entries


class PortViewerProvider(BaseProvider):
    """View TCP/UDP ports (netstat) and optionally kill owning processes."""

    name = "port_viewer"
    display_name = "Port Viewer"
    input_placeholder = "Search open ports..."
    icon = ICON_PORT

    def __init__(self, config: dict[str, Any] | None = None):
        super().__init__(config)
        self._tcp_listening_only: bool = bool(self.config.get("tcp_listening_only", True))
        self._include_established: bool = bool(self.config.get("include_established", False))
        self._lock = threading.Lock()
        self._generation = 0
        self._cached_pids: dict[int, str] | None = None
        self._cached_entries: list[_NetstatEntry] | None = None
        self._cache_time: float = 0.0

    def on_deactivate(self) -> None:
        with self._lock:
            self._generation += 1
            self._cached_pids = None
            self._cached_entries = None
            self._cache_time = 0.0

    def get_results(self, text: str, **kwargs: Any) -> list[ProviderResult]:
        cancel_event = kwargs.get("cancel_event")
        if cancel_event and cancel_event.is_set():
            return []

        query_raw = self.get_query_text(text)
        query = query_raw.strip()
        if not query:
            return [
                ProviderResult(
                    title="Port Viewer",
                    description="e.g. pv 80, pv tcp 443, pv chrome, pv kill 80",
                    icon_path=ICON_PORT,
                    provider=self.name,
                )
            ]

        tokens = [t for t in query.split() if t]
        tokens_lower = [t.lower() for t in tokens]

        kill_mode = False
        if tokens_lower and tokens_lower[0] in {"kill", "k"}:
            kill_mode = True
            tokens = tokens[1:]
            tokens_lower = tokens_lower[1:]

        proto = "all"
        if tokens_lower and tokens_lower[0] in {"tcp", "udp", "all"}:
            proto = tokens_lower[0]
            tokens = tokens[1:]
            tokens_lower = tokens_lower[1:]

        port_filter: int | None = None
        port_query: str | None = None
        pid_filter: int | None = None
        name_filter = ""

        # If kill_mode and first token is numeric, accept either PID or port.
        # If not kill_mode, numeric implies port.
        if tokens_lower:
            first = tokens_lower[0]
            if first.isdigit():
                val = int(first)
                if kill_mode:
                    # Heuristic: treat 1..65535 as port, otherwise as PID.
                    if 1 <= val <= 65535:
                        port_filter = val
                    elif val > 65535:
                        pid_filter = val
                else:
                    if 0 <= val <= 65535:
                        port_query = first
                tokens = tokens[1:]
                tokens_lower = tokens_lower[1:]

        if tokens_lower:
            name_filter = " ".join(tokens_lower).strip()

        now = time.monotonic()
        with self._lock:
            gen = self._generation
            if (
                self._cached_entries is not None
                and self._cached_pids is not None
                and (now - self._cache_time) < _SNAPSHOT_TTL
            ):
                pid_to_name = dict(self._cached_pids)
                entries: list[_NetstatEntry] | None = list(self._cached_entries)
            else:
                pid_to_name = {}
                entries = None

        if entries is None:
            if cancel_event and cancel_event.is_set():
                return []
            try:
                pid_to_name = {process.pid: process.exe for process in snapshot_processes()}
            except Exception as e:
                logging.warning("Port Viewer: process enumeration failed: %s", e)
                pid_to_name = {}

            if cancel_event and cancel_event.is_set():
                return []

            entries = _read_netstat()
            if cancel_event and cancel_event.is_set():
                return []

            if entries:
                with self._lock:
                    if gen != self._generation:
                        return []
                    self._cached_pids = dict(pid_to_name)
                    self._cached_entries = list(entries)
                    self._cache_time = time.monotonic()
            else:
                with self._lock:
                    if gen != self._generation:
                        return []

        if not entries:
            return [
                ProviderResult(
                    title="No ports found",
                    description="netstat returned no results or failed to run",
                    icon_path=ICON_PORT,
                    provider=self.name,
                )
            ]

        results: list[ProviderResult] = []

        for e in entries:
            if cancel_event and cancel_event.is_set():
                return []
            if proto != "all" and e.protocol != proto:
                continue

            # kill mode should include connected TCP rows so users can find a process by remote port too.
            # When filtering by name, show all connections (not just LISTENING).
            effective_include_established = self._include_established or bool(name_filter) or kill_mode
            effective_tcp_listening_only = self._tcp_listening_only and not name_filter

            if e.protocol == "tcp" and effective_tcp_listening_only and not effective_include_established:
                if e.state.upper() != "LISTENING":
                    continue
            if e.protocol == "tcp" and not effective_include_established and effective_tcp_listening_only is False:
                # If user explicitly wants non-listening TCP rows but doesn't include established, keep LISTENING only.
                if e.state and e.state.upper() != "LISTENING":
                    continue

            if pid_filter is not None and e.pid != pid_filter:
                continue
            # Port filtering:
            # - kill mode uses strict equality (safety)
            # - normal mode uses substring matching on the local port digits
            if port_filter is not None:
                # kill mode is strict equality (safety), but allow matching the foreign TCP port too.
                if e.local_port != port_filter:
                    if not (kill_mode and e.protocol == "tcp" and e.foreign_port == port_filter):
                        continue
            if port_query is not None:
                if e.local_port is None:
                    continue
                if port_query not in str(e.local_port):
                    continue

            pid = e.pid
            proc = pid_to_name.get(pid, "") if pid is not None else ""
            proc_display = proc or (f"PID {pid}" if pid is not None else "PID ?")

            if name_filter:
                hay = f"{proc_display} {e.local} {e.foreign} {e.protocol} {e.state}".lower()
                if name_filter not in hay:
                    continue

            if kill_mode:
                title = f"Kill {proc_display}"
                desc_bits = [e.protocol.upper(), e.local]
                if e.state:
                    desc_bits.append(e.state)
                if pid is not None:
                    desc_bits.append(f"PID {pid}")
                description = ", ".join(desc_bits)

                results.append(
                    ProviderResult(
                        title=title,
                        description=description,
                        icon_path="" if pid else ICON_PORT,
                        icon_source=ProcessIcon(pid) if pid else None,
                        provider=self.name,
                        action_data={"mode": "kill", "pid": pid, "proc": proc_display},
                    )
                )
            else:
                title = f"{e.protocol.upper()} {e.local}"
                if proc:
                    title += f"  ({proc})"
                desc_bits: list[str] = []
                if e.state:
                    desc_bits.append(e.state)
                if pid is not None:
                    desc_bits.append(f"PID {pid}")
                if e.foreign and e.foreign != "*:*":
                    desc_bits.append(f"-> {e.foreign}")
                description = ", ".join(desc_bits)
                copy_text = f"{e.protocol.upper()} {e.local} {e.state} PID {pid} {proc}".strip()

                results.append(
                    ProviderResult(
                        title=title,
                        description=description,
                        icon_path="" if pid else ICON_PORT,
                        icon_source=ProcessIcon(pid) if pid else None,
                        provider=self.name,
                        action_data={"mode": "copy", "text": copy_text},
                    )
                )

            if len(results) >= self.max_results:
                break

        if not results:
            return [
                ProviderResult(
                    title="No matching ports",
                    description="Try: pv 80, pv tcp 443, pv chrome, pv kill 80",
                    icon_path=ICON_PORT,
                    provider=self.name,
                )
            ]

        return results

    def execute(self, result: ProviderResult) -> bool:
        mode = result.action_data.get("mode", "")
        if mode == "copy":
            text = result.action_data.get("text", "")
            try:
                clipboard = QGuiApplication.clipboard()
                if clipboard and text:
                    clipboard.setText(text)
            except Exception as e:
                logging.warning("Port Viewer: clipboard copy failed: %s", e)
            return False

        if mode == "kill":
            pid = result.action_data.get("pid")
            if pid is None:
                return False
            try:
                ok = terminate_process(int(pid))
                if ok:
                    logging.info("Port Viewer: terminated PID %s", pid)
                    with self._lock:
                        self._generation += 1
                        self._cached_pids = None
                        self._cached_entries = None
                        self._cache_time = 0.0
                else:
                    logging.warning("Port Viewer: failed to terminate PID %s", pid)
            except Exception as e:
                logging.warning("Port Viewer: terminate failed: %s", e)
            return False

        return False
