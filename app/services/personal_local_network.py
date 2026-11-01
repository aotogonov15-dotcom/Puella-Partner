"""First-trial network precondition, NOT a firewall or a real execution grant.

Only registered fixture observers may enter synthetic issuance. Every gate reads
again; snapshots never authorize a later effect. OS observations cannot prevent
a reconnect between observations. Production issuance remains CLOSED.
"""
from dataclasses import dataclass, asdict
import hashlib
import ipaddress
import math
import threading
import time
import weakref

from app.services.personal_local_trial import canonical, _TrialState

COVERAGE = frozenset({'physical', 'virtual', 'hidden', 'vpn', 'usb-tether',
                      'ipv4', 'ipv6', 'all-compartments'})
MAX_READ_SECONDS = 1.0  # Observation freshness, not a Worker/operation timeout.
_LIVE = weakref.WeakKeyDictionary()
_LOCK = threading.RLock()


def _registered(value, kind):
    with _LOCK:
        ref = _LIVE.get(value) if type(value) is kind else None
        return ref is not None and ref() is value._state


def _register(value):
    with _LOCK:_LIVE[value] = weakref.ref(value._state)
    return value


@dataclass(frozen=True)
class AdapterFact:
    luid: int
    index: int
    guid: str
    kind: int
    admin: int
    oper: int


@dataclass(frozen=True)
class RouteFact:
    luid: int
    index: int
    destination: str
    prefix: int
    next_hop: str
    loopback: bool


@dataclass(frozen=True)
class NetworkInventory:
    sequence: int
    adapters: tuple[AdapterFact, ...]
    routes: tuple[RouteFact, ...]
    coverage: frozenset[str]


def _fingerprint(report):
    if (type(report) is not NetworkInventory or type(report.sequence) is not int or report.sequence <= 0
            or type(report.coverage) is not frozenset or report.coverage != COVERAGE
            or type(report.adapters) is not tuple or not 1 <= len(report.adapters) <= 256
            or type(report.routes) is not tuple or len(report.routes) > 4096):
        raise ValueError('network inventory incomplete or UNKNOWN')
    ids, indices, guids, loops = set(), set(), set(), set()
    for adapter in report.adapters:
        if (type(adapter) is not AdapterFact
                or any(type(n) is not int or n <= 0 for n in (adapter.luid, adapter.index, adapter.kind))
                or type(adapter.guid) is not str or len(adapter.guid) != 32
                or any(c not in '0123456789abcdef' for c in adapter.guid)
                or adapter.guid == '0'*32 or adapter.luid in ids or adapter.index in indices or adapter.guid in guids):
            raise ValueError('network adapter identity UNKNOWN')
        ids.add(adapter.luid);indices.add(adapter.index);guids.add(adapter.guid)
        if type(adapter.admin) is not int or type(adapter.oper) is not int:
            raise ValueError('network adapter state UNKNOWN')
        if adapter.kind == 24:
            if (adapter.admin, adapter.oper) != (1, 1):raise ValueError('loopback state UNKNOWN')
            loops.add((adapter.luid, adapter.index))
        elif adapter.admin != 2 or adapter.oper not in (2, 6):
            # No default route, unplugged cable, Wi-Fi off, or oper-down alone
            # is insufficient. Every non-loopback interface must be disabled.
            raise ValueError('external interface not administratively disabled')
    if not loops:raise ValueError('loopback inventory missing')
    for route in report.routes:
        if type(route) is not RouteFact or type(route.loopback) is not bool or not route.loopback:
            raise ValueError('external or unknown route')
        if (any(type(n) is not int or n <= 0 for n in (route.luid, route.index))
                or (route.luid, route.index) not in loops or type(route.prefix) is not int
                or type(route.destination) is not str or type(route.next_hop) is not str):
            raise ValueError('route interface mismatch')
        address, hop = ipaddress.ip_address(route.destination), ipaddress.ip_address(route.next_hop)
        if (address.version != hop.version or not hop.is_unspecified
                or not address.is_loopback or not (8 <= route.prefix <= 32 if address.version == 4 else route.prefix == 128)):
            raise ValueError('non-loopback route')
    value = dict(adapters=sorted((asdict(a) for a in report.adapters), key=lambda a:a['luid']),
                 routes=sorted((asdict(r) for r in report.routes), key=lambda r:canonical(r)), coverage=sorted(report.coverage))
    return hashlib.sha256(canonical(value)).hexdigest()


class NetworkIsolationObserver:
    def __init__(self, *args, **kwargs):raise ValueError('registered network observer required')

    @classmethod
    def native(cls):
        from app.services.windows_network_read import WindowsNetworkReadAPI
        return cls._new(WindowsNetworkReadAPI(), 'native-read-only', time.monotonic)

    @classmethod
    def fixture(cls, api, *, clock=time.monotonic):
        from app.services.windows_network_read import WindowsNetworkReadAPI
        if isinstance(api, (WindowsNetworkReadAPI, cls)):
            raise ValueError('native observations cannot authorize fixture execution')
        return cls._new(api, 'fixture-only', clock)

    @classmethod
    def _new(cls, api, realm, clock):
        result = object.__new__(cls);result._lock = threading.RLock()
        result._state = _TrialState(api=api, realm=realm, clock=clock, last=0, end=None,
                                   baseline=None, revoked=False, claimed=False)
        return _register(result)

    def snapshot(self):
        """Two fresh complete enumerations, parent monotonic clock only."""
        if not _registered(self, NetworkIsolationObserver):raise ValueError('unregistered network observer')
        with self._lock:
            state = self._state
            if state['revoked']:raise ValueError('network observation revoked')
            try:
                start = state['clock']();fingerprints = []
                for _ in range(2):
                    report = state['api'].read()
                    digest = _fingerprint(report)
                    if report.sequence <= state['last']:raise ValueError('replayed network observation')
                    state['last'] = report.sequence;fingerprints.append(digest)
                end = state['clock']()
                if (any(type(t) not in (int, float) or not math.isfinite(t) for t in (start, end))
                        or not 0 <= end-start <= MAX_READ_SECONDS
                        or state['end'] is not None and start < state['end'] or fingerprints[0] != fingerprints[1]
                        or state['baseline'] not in (None, fingerprints[0])):
                    raise ValueError('network observation stale or changed')
                state['baseline'] = fingerprints[0];state['end'] = end
                return fingerprints[0]
            except Exception:
                state['revoked'] = True
                raise


class TrialNetworkCondition:
    def __init__(self, *args, **kwargs):raise ValueError('fixture network binding required')

    @classmethod
    def capture_fixture(cls, config, spec, observer):
        from app.services.personal_local_authority import validate_synthetic, spec_wire
        validate_synthetic(config, spec)
        if not _registered(observer, NetworkIsolationObserver) or observer._state['realm'] != 'fixture-only':
            raise ValueError('registered fixture network observation required')
        with observer._lock:
            if observer._state['claimed']:raise ValueError('network observation already bound')
            observer._state['claimed'] = True  # Never refundable, even on UNKNOWN.
            result = object.__new__(cls);result._lock = threading.RLock()
            result._state = _TrialState(observer=observer, config=config.to_bytes(), spec=canonical(spec_wire(spec)),
                digest=observer.snapshot(), bound=None, used=False, revoked=False)
            return _register(result)

    def bind(self, approval, config, spec):
        from app.services.personal_local_authority import spec_wire
        if not _registered(self, TrialNetworkCondition):raise ValueError('unregistered network condition')
        with self._lock:
            state = self._state
            if (state['used'] or state['revoked'] or state['config'] != config.to_bytes()
                    or state['spec'] != canonical(spec_wire(spec))):
                raise ValueError('network trial binding mismatch or consumed')
            state['used'] = True
            state['bound'] = weakref.ref(approval)
            if state['observer'].snapshot() != state['digest']:
                state['revoked'] = True;raise ValueError('network trial changed')

    def current(self, approval):
        if not _registered(self, TrialNetworkCondition):return False
        with self._lock:
            state = self._state
            if state['revoked']:return False
            try:
                from app.services.personal_local_authority import spec_wire
                if (not state['used'] or state['bound']() is not approval
                        or approval._state['config'] != state['config']
                        or canonical(spec_wire(approval._state['spec'])) != state['spec']
                        or state['observer'].snapshot() != state['digest']):
                    raise ValueError('network condition no longer current')
                return True
            except Exception:
                state['revoked'] = True
                return False
