import ctypes
import ipaddress
import json
import logging
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from ctypes import byref, wintypes
from typing import Any, cast

from PyQt6.QtGui import QGuiApplication

from core.services.quick_launch.base_provider import (
    BaseProvider,
    ProviderMenuAction,
    ProviderMenuActionResult,
    ProviderResult,
)
from core.services.quick_launch.providers.resources.icons import ICON_IP_INFO
from core.utils.win32.bindings.iphlpapi import iphlpapi
from core.utils.win32.constants import (
    AF_INET,
    AF_INET6,
    AF_UNSPEC,
    ERROR_BUFFER_OVERFLOW,
    ERROR_NO_DATA,
    ERROR_SUCCESS,
    GAA_FLAG_SKIP_ANYCAST,
    GAA_FLAG_SKIP_DNS_SERVER,
    GAA_FLAG_SKIP_MULTICAST,
    IF_TYPE_SOFTWARE_LOOPBACK,
)
from core.utils.win32.structs import IP_ADAPTER_ADDRESSES, SOCKADDR_IN, SOCKADDR_IN6

_DEFAULT_SUBPROCESS_RUN: Any = subprocess.run


_IPCONFIG_CACHE_TTL = 30.0
_PUBLIC_CACHE_TTL = 60.0
_PUBLIC_ERROR_TTL = 15.0
_DNS_CACHE_TTL = 30.0
_DNS_CACHE_MAX = 64
_DNS_DEBOUNCE_SECONDS = 0.15
_PUBLIC_IP_URL = "https://ipinfo.io/json"

_TOOLS: dict[str, dict[str, str]] = {
    "info": {
        "name": "My Interfaces",
        "description": "Show local network interfaces with IP and MAC",
    },
    "public": {
        "name": "Public IP",
        "description": "Fetch your external IP address (online)",
    },
    "calc": {
        "name": "Subnet Calculator",
        "description": "Calculate network, broadcast, host range from CIDR",
    },
    "check": {
        "name": "IP Check",
        "description": "Analyze an IP address (type, class, binary, hex)",
    },
    "dns": {
        "name": "DNS Lookup",
        "description": "Resolve a hostname to IP addresses",
    },
    "mac": {
        "name": "MAC Addresses",
        "description": "List MAC addresses of all network adapters",
    },
}


def _read_adapters_native() -> list[dict[str, str]] | None:
    """Read local adapters via iphlpapi.GetAdaptersAddresses (locale-independent, ~10x-30x faster)."""
    try:
        size = wintypes.ULONG(32 * 1024)
        flags = GAA_FLAG_SKIP_ANYCAST | GAA_FLAG_SKIP_MULTICAST | GAA_FLAG_SKIP_DNS_SERVER
        head: Any = None
        for _ in range(3):
            buf = ctypes.create_string_buffer(size.value)
            head = ctypes.cast(buf, ctypes.POINTER(IP_ADAPTER_ADDRESSES))
            rc = int(iphlpapi.GetAdaptersAddresses(AF_UNSPEC, flags, None, head, byref(size)))
            if rc == ERROR_SUCCESS:
                break
            if rc == ERROR_NO_DATA:
                return []
            if rc != ERROR_BUFFER_OVERFLOW:
                return None
        else:
            return None

        adapters: list[dict[str, str]] = []
        current = head
        while current:
            adapter = current.contents
            current = adapter.Next
            if not adapter.FriendlyName or adapter.IfType == IF_TYPE_SOFTWARE_LOOPBACK:
                continue
            info: dict[str, str] = {"name": str(adapter.FriendlyName)}
            if adapter.Description:
                info["desc"] = str(adapter.Description)
            mac_len = int(adapter.PhysicalAddressLength)
            if 0 < mac_len <= 8:
                info["mac"] = "-".join(f"{adapter.PhysicalAddress[i]:02X}" for i in range(mac_len))
            unicast = adapter.FirstUnicastAddress
            while unicast:
                sa = unicast.contents.Address.lpSockaddr
                if sa:
                    fam = sa.contents.sa_family
                    if fam == AF_INET and "ipv4" not in info:
                        s4 = ctypes.cast(sa, ctypes.POINTER(SOCKADDR_IN)).contents
                        info["ipv4"] = socket.inet_ntop(socket.AF_INET, bytes(s4.sin_addr))
                        plen = int(unicast.contents.OnLinkPrefixLength)
                        if 0 <= plen <= 32:
                            mask_int = (0xFFFFFFFF << (32 - plen)) & 0xFFFFFFFF if plen else 0
                            info["mask"] = socket.inet_ntoa(mask_int.to_bytes(4, "big"))
                    elif fam == AF_INET6 and "ipv6" not in info:
                        s6 = ctypes.cast(sa, ctypes.POINTER(SOCKADDR_IN6)).contents
                        info["ipv6"] = socket.inet_ntop(socket.AF_INET6, bytes(s6.sin6_addr))
                unicast = unicast.contents.Next
            if info.get("ipv4") or info.get("mac"):
                adapters.append(info)
        return adapters
    except Exception:
        return None


def _parse_ipconfig() -> list[dict[str, str]]:
    if subprocess.run is _DEFAULT_SUBPROCESS_RUN:
        native = _read_adapters_native()
        if native is not None:
            return native

    try:
        result = subprocess.run(
            ["ipconfig", "/all"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        output = result.stdout
    except Exception:
        return []

    adapters: list[dict[str, str]] = []
    current: dict[str, str] = {}

    for line in output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if not line.startswith(" ") and not line.startswith("\t"):
            if "adapter" in line.lower():
                if current.get("name"):
                    adapters.append(current)
                name = line.split("adapter", 1)[-1].strip().rstrip(":")
                current = {"name": name}
            continue
        if ":" not in stripped:
            continue
        key, _, val = stripped.partition(":")
        key = key.strip().lower()
        val = val.strip()
        if not val:
            continue
        if "physical address" in key and "mac" not in current:
            current["mac"] = val.upper()
        elif "ipv4 address" in key and "ipv4" not in current:
            current["ipv4"] = val.split("(")[0].strip()
        elif ("link-local ipv6" in key or "ipv6 address" in key) and "ipv6" not in current:
            current["ipv6"] = val.split("%")[0].strip()
        elif "subnet mask" in key and "mask" not in current:
            current["mask"] = val
        elif "description" in key and "desc" not in current:
            current["desc"] = val

    if current.get("name"):
        adapters.append(current)

    return [a for a in adapters if a.get("ipv4") or a.get("mac")]


class IpInfoProvider(BaseProvider):
    """IP and network information utilities.

    Type the prefix (default ``ip``) to see available tools, then pick one
    or type a sub-command directly, e.g. ``ip info``, ``ip calc 10.0.0.0/24``.
    """

    name = "ip_info"
    display_name = "IP / Network Info"
    icon = ICON_IP_INFO
    input_placeholder = "Pick a tool or type a command..."

    def __init__(self, config: dict[str, Any] | None = None):
        super().__init__(config)
        self._lock = threading.Lock()
        self._generation = 0
        self._shutdown = False
        self._ipconfig_cache: tuple[float, list[dict[str, str]]] | None = None
        self._ipconfig_fetching_gen: int | None = None
        self._public_cache: tuple[float, float, list[ProviderResult]] | None = None
        self._public_fetching_gen: int | None = None
        self._dns_cache: dict[str, tuple[float, list[ProviderResult]]] = {}
        self._dns_inflight: tuple[str, int] | None = None
        self._dns_gen = 0
        self._dns_cancel = threading.Event()
        self._connect_about_to_quit()

    def on_deactivate(self) -> None:
        with self._lock:
            self._generation += 1
            self._ipconfig_cache = None
            self._ipconfig_fetching_gen = None
            self._public_fetching_gen = None
            self._dns_cache.clear()
            self._dns_inflight = None
            self._dns_gen += 1
            self._dns_cancel.set()
            self._dns_cancel = threading.Event()

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown = True
            self._generation += 1
            self._ipconfig_cache = None
            self._ipconfig_fetching_gen = None
            self._public_cache = None
            self._public_fetching_gen = None
            self._dns_cache.clear()
            self._dns_inflight = None
            self._dns_gen += 1
            self._dns_cancel.set()
        super().shutdown()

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

    def match(self, text: str) -> bool:
        if self.prefix:
            stripped = text.strip()
            return stripped == self.prefix or stripped.startswith(self.prefix + " ")
        return True

    def get_results(self, text: str, **kwargs: Any) -> list[ProviderResult]:
        cancel_event = kwargs.get("cancel_event")
        if cancel_event and cancel_event.is_set():
            return []

        query = self.get_query_text(text).strip()
        parts = query.split(None, 1)

        if not query:
            return self._tool_tiles()

        tool_key = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        handler = {
            "info": self._info_results,
            "public": self._public_results,
            "calc": self._calc_results,
            "check": self._check_results,
            "dns": self._dns_results,
            "mac": self._mac_results,
        }.get(tool_key)

        if handler:
            if cancel_event and cancel_event.is_set():
                return []
            return handler(arg)

        filtered = self._filter_tools(query)
        if filtered:
            return filtered
        return self._tool_tiles()

    def execute(self, result: ProviderResult) -> bool | None:
        data = result.action_data
        copy_text = data.get("copy")
        if copy_text is not None:
            clipboard = QGuiApplication.clipboard()
            if clipboard:
                clipboard.setText(str(copy_text))
            return True
        return None

    def get_context_menu_actions(self, result: ProviderResult) -> list[ProviderMenuAction]:
        actions: list[ProviderMenuAction] = []
        data = result.action_data
        if data.get("copy") is not None:
            actions.append(ProviderMenuAction(id="copy", label="Copy to clipboard"))
        return actions

    def execute_context_menu_action(self, action_id: str, result: ProviderResult) -> ProviderMenuActionResult:
        data = result.action_data
        if action_id == "copy":
            copy_text = data.get("copy", "")
            clipboard = QGuiApplication.clipboard()
            if clipboard:
                clipboard.setText(str(copy_text))
            return ProviderMenuActionResult(close_popup=True)
        return ProviderMenuActionResult()

    def get_query_text(self, text: str) -> str:
        if self.prefix and text.strip().startswith(self.prefix):
            return text.strip()[len(self.prefix) :].strip()
        return text.strip()

    def _tool_tiles(self) -> list[ProviderResult]:
        results: list[ProviderResult] = []
        for key, info in _TOOLS.items():
            results.append(
                ProviderResult(
                    title=info["name"],
                    description=info["description"],
                    icon_path=ICON_IP_INFO,
                    provider=self.name,
                    query=f"{key} ",
                )
            )
        return results

    def _filter_tools(self, query: str) -> list[ProviderResult]:
        q = query.lower()
        results: list[ProviderResult] = []
        for key, info in _TOOLS.items():
            if q in key or q in info["name"].lower() or q in info["description"].lower():
                results.append(
                    ProviderResult(
                        title=info["name"],
                        description=info["description"],
                        icon_path=ICON_IP_INFO,
                        provider=self.name,
                        query=f"{key} ",
                    )
                )
        return results

    def _make_result(self, title: str, description: str, copy_text: str) -> ProviderResult:
        return ProviderResult(
            title=title,
            description=description,
            icon_path=ICON_IP_INFO,
            provider=self.name,
            action_data={"copy": copy_text},
        )

    def _get_cached_ipconfig(self) -> list[dict[str, str]] | None:
        """Return cached ipconfig adapters if fresh, otherwise trigger a background refresh."""
        now = time.monotonic()
        gen_to_fetch: int | None = None
        with self._lock:
            if self._shutdown:
                return []
            if self._ipconfig_cache is not None:
                ts, adapters = self._ipconfig_cache
                if (now - ts) < _IPCONFIG_CACHE_TTL:
                    return [dict(a) for a in adapters]
            if self._ipconfig_fetching_gen != self._generation:
                self._ipconfig_fetching_gen = self._generation
                gen_to_fetch = self._generation

        if gen_to_fetch is not None:

            def _do_fetch() -> None:
                adapters = _parse_ipconfig()
                should_refresh = False
                with self._lock:
                    if not self._shutdown and gen_to_fetch == self._generation:
                        self._ipconfig_cache = (time.monotonic(), adapters)
                        should_refresh = True
                    if self._ipconfig_fetching_gen == gen_to_fetch:
                        self._ipconfig_fetching_gen = None
                if should_refresh:
                    self._emit_refresh()

            threading.Thread(target=_do_fetch, daemon=True).start()

        return None

    def _info_results(self, arg: str) -> list[ProviderResult]:
        adapters = self._get_cached_ipconfig()
        if adapters is None:
            return [
                ProviderResult(
                    title="Loading network interfaces...",
                    description="Reading local adapters",
                    icon_path=ICON_IP_INFO,
                    provider=self.name,
                    is_loading=True,
                )
            ]
        if not adapters:
            return [self._make_result("No network interfaces found", "Could not read ipconfig output", "")]

        results: list[ProviderResult] = []
        hostname = socket.gethostname()
        results.append(self._make_result(f"Hostname: {hostname}", "Click to copy", hostname))

        for adapter in adapters:
            name = adapter.get("name", "Unknown")
            desc = adapter.get("desc", "")
            ipv4 = adapter.get("ipv4", "")
            ipv6 = adapter.get("ipv6", "")
            mask = adapter.get("mask", "")
            mac = adapter.get("mac", "")

            label = name
            if desc:
                label = f"{name} ({desc[:40]})" if len(desc) > 40 else f"{name} ({desc})"

            parts: list[str] = []
            if ipv4:
                parts.append(ipv4)
            if mask:
                parts.append(f"mask {mask}")
            if mac:
                parts.append(mac)
            detail = " | ".join(parts)

            copy_val = ipv4 or mac or name
            results.append(self._make_result(label, detail, copy_val))

            if ipv6:
                results.append(self._make_result(f"  IPv6: {ipv6}", f"{name} - Click to copy", ipv6))

        return results

    def _fetch_public_ip(self) -> tuple[bool, list[ProviderResult]]:
        results: list[ProviderResult] = []
        try:
            req = urllib.request.Request(
                _PUBLIC_IP_URL,
                headers={"User-Agent": "yasb-quick-launch/1.0"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
                data = json.loads(resp.read().decode("utf-8"))

            ip = str(data.get("query") or data.get("ip") or "Unknown")
            results.append(self._make_result(f"Public IP: {ip}", "Click to copy", ip))

            raw_conn = data.get("connection")
            conn: dict[str, Any] = cast(dict[str, Any], raw_conn) if isinstance(raw_conn, dict) else {}
            isp = str(data.get("isp") or conn.get("isp") or "")
            if isp:
                results.append(self._make_result(f"ISP: {isp}", "Click to copy", isp))

            org = str(data.get("org") or conn.get("org") or "")
            if org and org != isp:
                results.append(self._make_result(f"Organization: {org}", "Click to copy", org))

            city = str(data.get("city") or "")
            region = str(data.get("regionName") or data.get("region") or "")
            country = str(data.get("country") or "")
            location_parts = [p for p in [city, region, country] if p]
            if location_parts:
                loc = ", ".join(location_parts)
                results.append(self._make_result(f"Location: {loc}", "Click to copy", loc))

            tz_raw = data.get("timezone")
            tz = str(cast(dict[str, Any], tz_raw).get("id") or "") if isinstance(tz_raw, dict) else str(tz_raw or "")
            if tz:
                results.append(self._make_result(f"Timezone: {tz}", "Click to copy", tz))

            conn_asn = conn.get("asn")
            asn = str(data.get("as") or (f"AS{conn_asn}" if conn_asn else ""))
            if asn:
                results.append(self._make_result(f"AS: {asn}", "Click to copy", asn))

            return True, results

        except urllib.error.URLError as e:
            reason = getattr(e, "reason", str(e))
            logging.warning("IP Info: failed to fetch public IP: %s", reason)
            results.append(self._make_result("Could not fetch public IP", "Check your internet connection", ""))
            return False, results
        except Exception as e:
            logging.warning("IP Info: unexpected error fetching public IP: %s", e)
            results.append(self._make_result("Could not fetch public IP", str(e), ""))
            return False, results

    def _public_results(self, arg: str) -> list[ProviderResult]:
        now = time.monotonic()
        gen_to_fetch: int | None = None
        with self._lock:
            if self._shutdown:
                return []
            if self._public_cache is not None:
                ts, ttl, cached = self._public_cache
                if (now - ts) < ttl:
                    return list(cached)
            if self._public_fetching_gen != self._generation:
                self._public_fetching_gen = self._generation
                gen_to_fetch = self._generation

        if gen_to_fetch is not None:

            def _do_fetch() -> None:
                ok, results = self._fetch_public_ip()
                ttl = _PUBLIC_CACHE_TTL if ok else _PUBLIC_ERROR_TTL
                should_refresh = False
                with self._lock:
                    if not self._shutdown and gen_to_fetch == self._generation:
                        self._public_cache = (time.monotonic(), ttl, results)
                        should_refresh = True
                    if self._public_fetching_gen == gen_to_fetch:
                        self._public_fetching_gen = None
                if should_refresh:
                    self._emit_refresh()

            threading.Thread(target=_do_fetch, daemon=True).start()

        return [
            ProviderResult(
                title="Fetching public IP...",
                description="Querying external IP service",
                icon_path=ICON_IP_INFO,
                provider=self.name,
                is_loading=True,
            )
        ]

    def _calc_results(self, arg: str) -> list[ProviderResult]:
        if not arg:
            return [self._make_result("Type a CIDR notation after 'calc'", "e.g. ip calc 192.168.1.0/24", "")]

        try:
            network = ipaddress.ip_network(arg.strip(), strict=False)
        except ValueError:
            return [self._make_result("Invalid CIDR notation", f"Could not parse '{arg}'", "")]

        results: list[ProviderResult] = []
        results.append(
            self._make_result(
                f"Network: {network.network_address}",
                f"/{network.prefixlen}",
                str(network.network_address),
            )
        )

        if isinstance(network, ipaddress.IPv4Network):
            results.append(
                self._make_result(
                    f"Broadcast: {network.broadcast_address}",
                    "Click to copy",
                    str(network.broadcast_address),
                )
            )
            results.append(
                self._make_result(
                    f"Netmask: {network.netmask}",
                    f"Wildcard: {network.hostmask}",
                    str(network.netmask),
                )
            )
            results.append(
                self._make_result(
                    f"Wildcard: {network.hostmask}",
                    "Click to copy",
                    str(network.hostmask),
                )
            )

        num_hosts = (
            network.num_addresses - 2
            if network.prefixlen < 31 and isinstance(network, ipaddress.IPv4Network)
            else network.num_addresses
        )
        results.append(
            self._make_result(
                f"Total Hosts: {num_hosts:,}",
                f"Total addresses: {network.num_addresses:,}",
                str(num_hosts),
            )
        )

        if isinstance(network, ipaddress.IPv4Network) and network.prefixlen < 31:
            first = str(network.network_address + 1)
            last = str(network.broadcast_address - 1)
            range_str = f"{first} - {last}"
            results.append(
                self._make_result(
                    f"Host Range: {range_str}",
                    "Click to copy",
                    range_str,
                )
            )

        results.append(
            self._make_result(
                f"CIDR: {network.with_prefixlen}",
                "Click to copy",
                network.with_prefixlen,
            )
        )

        return results

    def _check_results(self, arg: str) -> list[ProviderResult]:
        if not arg:
            return [self._make_result("Type an IP address after 'check'", "e.g. ip check 192.168.1.1", "")]

        try:
            addr = ipaddress.ip_address(arg.strip())
        except ValueError:
            return [self._make_result("Invalid IP address", f"Could not parse '{arg}'", "")]

        results: list[ProviderResult] = []
        results.append(self._make_result(str(addr), f"Version: IPv{addr.version}", str(addr)))

        if addr.is_private:
            results.append(self._make_result("Type: Private", "RFC 1918 private address", "Private"))
        elif addr.is_loopback:
            results.append(self._make_result("Type: Loopback", "Loopback address", "Loopback"))
        elif addr.is_link_local:
            results.append(self._make_result("Type: Link-Local", "Link-local address", "Link-Local"))
        elif addr.is_multicast:
            results.append(self._make_result("Type: Multicast", "Multicast address", "Multicast"))
        elif addr.is_reserved:
            results.append(self._make_result("Type: Reserved", "Reserved address", "Reserved"))
        else:
            results.append(self._make_result("Type: Public", "Globally routable address", "Public"))

        if addr.version == 4:
            first_octet = int(str(addr).split(".")[0])
            if first_octet <= 127:
                ip_class = "A"
            elif first_octet <= 191:
                ip_class = "B"
            elif first_octet <= 223:
                ip_class = "C"
            elif first_octet <= 239:
                ip_class = "D (Multicast)"
            else:
                ip_class = "E (Reserved)"
            results.append(self._make_result(f"Class: {ip_class}", "Click to copy", ip_class))

            octets = str(addr).split(".")
            binary = ".".join(format(int(o), "08b") for o in octets)
            results.append(self._make_result(f"Binary: {binary}", "Click to copy", binary))

            hex_str = ".".join(format(int(o), "02X") for o in octets)
            results.append(self._make_result(f"Hex: {hex_str}", "Click to copy", hex_str))

            int_val = int(addr)
            results.append(self._make_result(f"Integer: {int_val}", "Click to copy", str(int_val)))
        else:
            expanded = addr.exploded
            results.append(self._make_result(f"Expanded: {expanded}", "Click to copy", expanded))
            int_val = int(addr)
            results.append(self._make_result(f"Integer: {int_val}", "Click to copy", str(int_val)))

        results.append(
            self._make_result(
                f"Reverse DNS: {addr.reverse_pointer}",
                "Click to copy",
                addr.reverse_pointer,
            )
        )

        return results

    def _resolve_dns_sync(self, hostname: str) -> list[ProviderResult]:
        results: list[ProviderResult] = []
        try:
            addr_infos = socket.getaddrinfo(hostname, None)
            seen: set[str] = set()
            ipv4_addrs: list[str] = []
            ipv6_addrs: list[str] = []

            for family, _, _, _, sockaddr in addr_infos:
                ip = str(sockaddr[0])
                if ip in seen:
                    continue
                seen.add(ip)
                if family == socket.AF_INET:
                    ipv4_addrs.append(ip)
                elif family == socket.AF_INET6:
                    ipv6_addrs.append(ip)

            results.append(
                self._make_result(
                    f"DNS: {hostname}",
                    f"Found {len(ipv4_addrs)} IPv4, {len(ipv6_addrs)} IPv6 addresses",
                    hostname,
                )
            )

            for ip in ipv4_addrs:
                results.append(self._make_result(f"IPv4: {ip}", "Click to copy", ip))

            for ip in ipv6_addrs:
                results.append(self._make_result(f"IPv6: {ip}", "Click to copy", ip))

        except socket.gaierror:
            results.append(self._make_result(f"Could not resolve '{hostname}'", "DNS lookup failed", ""))
        except Exception as e:
            logging.warning("IP Info: DNS lookup error: %s", e)
            results.append(self._make_result("DNS lookup failed", str(e), ""))

        return results

    def _dns_results(self, arg: str) -> list[ProviderResult]:
        if not arg:
            return [self._make_result("Type a hostname after 'dns'", "e.g. ip dns google.com", "")]

        hostname = arg.strip()
        now = time.monotonic()
        should_spawn = False
        with self._lock:
            if self._shutdown:
                return []
            cached = self._dns_cache.get(hostname)
            if cached is not None and (now - cached[0]) < _DNS_CACHE_TTL:
                return list(cached[1])
            if self._dns_inflight is None or self._dns_inflight[0] != hostname:
                self._dns_cancel.set()
                cancel_evt = threading.Event()
                self._dns_cancel = cancel_evt
                self._dns_gen += 1
                dns_gen = self._dns_gen
                gen = self._generation
                self._dns_inflight = (hostname, dns_gen)
                should_spawn = True
            else:
                cancel_evt = self._dns_cancel
                dns_gen = self._dns_inflight[1]
                gen = self._generation

        if should_spawn:

            def _do_dns() -> None:
                if cancel_evt.wait(_DNS_DEBOUNCE_SECONDS):
                    return
                with self._lock:
                    if self._shutdown or cancel_evt.is_set() or gen != self._generation:
                        return
                results = self._resolve_dns_sync(hostname)
                should_refresh = False
                with self._lock:
                    if not self._shutdown and gen == self._generation:
                        if len(self._dns_cache) >= _DNS_CACHE_MAX:
                            oldest = min(self._dns_cache, key=lambda k: self._dns_cache[k][0])
                            self._dns_cache.pop(oldest, None)
                        self._dns_cache[hostname] = (time.monotonic(), results)
                        if self._dns_inflight == (hostname, dns_gen):
                            self._dns_inflight = None
                            should_refresh = True
                if should_refresh:
                    self._emit_refresh()

            threading.Thread(target=_do_dns, daemon=True).start()

        return [
            ProviderResult(
                title=f"Resolving {hostname}...",
                description="Performing DNS lookup",
                icon_path=ICON_IP_INFO,
                provider=self.name,
                is_loading=True,
            )
        ]

    def _mac_results(self, arg: str) -> list[ProviderResult]:
        adapters = self._get_cached_ipconfig()
        if adapters is None:
            return [
                ProviderResult(
                    title="Loading network adapters...",
                    description="Reading MAC addresses",
                    icon_path=ICON_IP_INFO,
                    provider=self.name,
                    is_loading=True,
                )
            ]
        mac_adapters = [a for a in adapters if a.get("mac")]

        if not mac_adapters:
            return [self._make_result("No MAC addresses found", "Could not read network adapters", "")]

        results: list[ProviderResult] = []
        for adapter in mac_adapters:
            name = adapter.get("name", "Unknown")
            mac = adapter.get("mac", "")
            desc = adapter.get("desc", "")
            detail = desc if desc else name
            results.append(self._make_result(f"{name}: {mac}", detail, mac))

        return results
