"""Wrappers for iphlpapi (IP Helper API) win32 API functions"""

from ctypes import WinDLL, c_int, c_void_p
from ctypes.wintypes import BOOL, DWORD, PDWORD, PULONG, ULONG

iphlpapi = WinDLL("iphlpapi", use_last_error=True)

# GetIfEntry2 - Get interface statistics
iphlpapi.GetIfEntry2.argtypes = [c_void_p]  # Pointer to MIB_IF_ROW2
iphlpapi.GetIfEntry2.restype = DWORD

# GetAdaptersAddresses - Get adapter addresses
iphlpapi.GetAdaptersAddresses.argtypes = [ULONG, ULONG, c_void_p, c_void_p, PULONG]
iphlpapi.GetAdaptersAddresses.restype = ULONG

# GetExtendedTcpTable - Get IPv4/IPv6 TCP connection table with owning PIDs
iphlpapi.GetExtendedTcpTable.argtypes = [c_void_p, PDWORD, BOOL, ULONG, c_int, ULONG]
iphlpapi.GetExtendedTcpTable.restype = DWORD

# GetExtendedUdpTable - Get IPv4/IPv6 UDP listener table with owning PIDs
iphlpapi.GetExtendedUdpTable.argtypes = [c_void_p, PDWORD, BOOL, ULONG, c_int, ULONG]
iphlpapi.GetExtendedUdpTable.restype = DWORD
