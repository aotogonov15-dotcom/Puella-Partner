"""Deferred IP Helper read-only boundary. No adapter changes, probes or grants.

IP Helper rows alone do not establish all-compartment/device completeness.
Thus native reports deliberately lack COVERAGE and cannot authorize a Trial.
Only fake DLL tables exercise this ABI in this Offline task.
"""
import ctypes as c

U8, U16, U32, U64 = c.c_uint8, c.c_uint16, c.c_uint32, c.c_uint64


class IfRow(c.Structure):
    _fields_ = [('luid', U64), ('index', U32), ('guid', U8*16), ('alias', U16*257), ('description', U16*257),
        ('physical_length', U32), ('physical', U8*32), ('permanent', U8*32), ('mtu', U32), ('kind', U32),
        ('tunnel', U32), ('media', U32), ('physical_medium', U32), ('access', U32), ('direction', U32),
        ('flags', U8), ('oper', U32), ('admin', U32), ('media_state', U32), ('network_guid', U8*16),
        ('connection', U32), ('transmit', U64), ('receive', U64), ('statistics', U64*18)]


class Sockaddr(c.Union):
    _fields_ = [('family', U16), ('raw', U8*28), ('alignment', U32)]


class Prefix(c.Structure):
    _fields_ = [('address', Sockaddr), ('length', U8)]


class RouteRow(c.Structure):
    _fields_ = [('luid', U64), ('index', U32), ('destination', Prefix), ('next_hop', Sockaddr),
        ('site_prefix', U8), ('valid', U32), ('preferred', U32), ('metric', U32), ('protocol', U32),
        ('loopback', U8), ('autoconfigure', U8), ('publish', U8), ('immortal', U8), ('age', U32), ('origin', U32)]


class WindowsNetworkReadAPI:
    def __init__(self):self._sequence = 0  # No OS query or DLL loading here.

    def _dll(self):
        api = c.WinDLL('iphlpapi.dll', winmode=0x800, use_last_error=True)  # SYSTEM32 only.
        api.GetIfTable2Ex.argtypes, api.GetIfTable2Ex.restype = [c.c_int, c.POINTER(c.c_void_p)], U32
        api.GetIpForwardTable2.argtypes, api.GetIpForwardTable2.restype = [U16, c.POINTER(c.c_void_p)], U32
        api.FreeMibTable.argtypes, api.FreeMibTable.restype = [c.c_void_p], None
        return api

    def _rows(self, api, function, argument, row, limit):
        class Table(c.Structure):_fields_ = [('count', U32), ('rows', row*1)]
        pointer = c.c_void_p()
        try:
            error = function(argument, c.byref(pointer))
            if error != 0 or not pointer:raise OSError('network enumeration UNKNOWN')
            count = U32.from_address(pointer.value).value
            if count > limit:raise ValueError('network table exceeds bound')
            return tuple(row.from_buffer_copy(c.string_at(pointer.value+Table.rows.offset+i*c.sizeof(row), c.sizeof(row)))
                         for i in range(count))
        finally:
            if pointer:
                try:api.FreeMibTable(pointer)
                except BaseException:
                    from app.services.fresh_private_directory import _hold_unknown
                    _hold_unknown()  # Exact allocation/frame; never attempt a second free.
                    raise

    def read(self):
        from app.services.personal_local_network import AdapterFact, RouteFact, NetworkInventory
        import ipaddress
        if c.sizeof(IfRow) != 1352 or c.sizeof(RouteRow) != 104:
            raise ValueError('network ABI UNKNOWN')
        api = self._dll()
        adapters = self._rows(api, api.GetIfTable2Ex, 1, IfRow, 256)  # MibIfTableRaw includes filter interfaces.
        routes = self._rows(api, api.GetIpForwardTable2, 0, RouteRow, 4096)  # AF_UNSPEC: IPv4 + IPv6.
        def address(value):
            if value.family not in (2, 23):raise ValueError('network address family UNKNOWN')
            return str(ipaddress.ip_address(bytes(value.raw[4:8] if value.family == 2 else value.raw[8:24])))
        result = tuple(AdapterFact(r.luid, r.index, bytes(r.guid).hex(), r.kind, r.admin, r.oper) for r in adapters)
        paths = tuple(RouteFact(r.luid, r.index, address(r.destination.address), r.destination.length,
                                address(r.next_hop), bool(r.loopback)) for r in routes)
        self._sequence += 1
        return NetworkInventory(self._sequence, result, paths, frozenset({'ipv4', 'ipv6'}))
