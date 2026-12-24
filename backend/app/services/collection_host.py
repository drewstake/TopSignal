"""Passive Windows counters for the Context archive. No addresses, names or probes."""
import ctypes as c
import sys
import time


class _Interface(c.Structure):
    # Windows SDK MIB_IFROW. Explicit-width fields also allow offline layout checks.
    _fields_ = [
        ("name", c.c_uint16*256), ("index", c.c_uint32), ("kind", c.c_uint32),
        ("mtu", c.c_uint32), ("speed", c.c_uint32), ("length", c.c_uint32),
        ("address", c.c_ubyte*8), ("admin", c.c_uint32), ("status", c.c_uint32),
        ("changed", c.c_uint32), ("rx", c.c_uint32), ("unicast", c.c_uint32),
        ("multicast", c.c_uint32), ("discards", c.c_uint32), ("errors", c.c_uint32),
        ("unknown", c.c_uint32), ("tx", c.c_uint32), ("outbound", c.c_uint32*6),
        ("description", c.c_ubyte*256),
    ]


class _Interfaces(c.Structure):
    _fields_ = [("count", c.c_uint32), ("rows", _Interface*64)]


def _counters(kernel, ip):
    result = {}
    # GetSystemTimes includes idle ticks in kernel time. Save raw cumulative
    # counts so a delayed sample still measures the actual interval.
    idle, system, user = (c.c_uint64() for _ in range(3))
    if kernel.GetSystemTimes(c.byref(idle), c.byref(system), c.byref(user)):
        result.update(idle=idle.value, total=system.value+user.value)
    memory = (c.c_uint64*8)()
    memory[0] = c.sizeof(memory)  # MEMORYSTATUSEX starts with two DWORDs.
    if kernel.GlobalMemoryStatusEx(memory):
        result["free_mb"] = memory[2]//1024**2
    for family, suffix in ((2, "4"), (23, "6")):
        tcp = (c.c_uint32*15)()  # MIB_TCPSTATS
        if not ip.GetTcpStatisticsEx(tcp, family):
            for i, field in ((7, "resets"), (9, "in"), (10, "out"), (11, "retransmits")):
                result[field+suffix] = tcp[i]
    interfaces = _Interfaces()
    size = c.c_uint32(c.sizeof(interfaces))
    if not ip.GetIfTable(c.byref(interfaces), c.byref(size), False):
        # Filter interfaces can mirror the physical adapter's counters. Do
        # not sum those copies. Compare samples only for the same index.
        ethernet = (r for r in interfaces.rows[:interfaces.count] if r.kind == 6 and r.status == 5)
        link = max(ethernet, key=lambda r: (r.unicast, -r.index), default=None)
        if link:
            result.update(interface=link.index, discards=link.discards, errors=link.errors,
                          rx=link.rx, tx=link.tx)
    return result


def sample():
    if sys.platform == "win32":
        try:
            start = time.perf_counter()
            data = _counters(c.windll.kernel32, c.windll.iphlpapi)
            data["sample_ms"] = round(1000*(time.perf_counter()-start), 2)
            return data
        except (OSError, AttributeError, c.ArgumentError):
            return None
