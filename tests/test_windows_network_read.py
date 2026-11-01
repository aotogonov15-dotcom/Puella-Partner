"""ABI tables from fake DLLs only; real iphlpapi is never loaded."""
import ctypes as c
from types import SimpleNamespace

import pytest

from app.services.windows_network_read import WindowsNetworkReadAPI, IfRow, RouteRow, U32
from app.services.personal_local_network import COVERAGE, NetworkIsolationObserver


def fake_api(error=0, count=1):
    allocations=[];freed=[];calls=[]
    def table(row, populate):
        def read(argument, output):
            calls.append((row.__name__, argument))
            class Table(c.Structure):_fields_=[('count', U32), ('rows', row*1)]
            value=Table();value.count=count;populate(value.rows[0]);allocations.append(value)
            c.cast(output,c.POINTER(c.c_void_p))[0]=c.cast(c.pointer(value),c.c_void_p)
            return error
        return read
    def adapter(row):
        row.luid=row.index=1;row.guid[0]=1;row.kind=24;row.admin=row.oper=1
    def route(row):
        row.luid=row.index=1;row.destination.address.family=row.next_hop.family=2
        row.destination.address.raw[4]=127;row.destination.length=8;row.loopback=1
    dll=SimpleNamespace(GetIfTable2Ex=table(IfRow,adapter),GetIpForwardTable2=table(RouteRow,route),
                        FreeMibTable=lambda pointer:freed.append(pointer.value))
    return dll,calls,allocations,freed


def test_readonly_raw_both_families_and_exact_free_without_claiming_completeness(monkeypatch):
    api=WindowsNetworkReadAPI();dll,calls,allocations,freed=fake_api()
    monkeypatch.setattr(api,'_dll',lambda:dll)
    report=api.read()
    assert c.sizeof(IfRow)==1352 and c.sizeof(RouteRow)==104
    assert calls==[('IfRow',1),('RouteRow',0)]  # SDK enum: Normal=0, Raw=1, NormalWithoutStatistics=2.
    assert len(freed)==len(set(freed))==2
    assert report.adapters[0].kind==24 and report.routes[0].destination=='127.0.0.0'
    assert report.coverage != COVERAGE  # Native enumeration alone must stay UNKNOWN.
    with pytest.raises(ValueError):NetworkIsolationObserver._new(api,'native-read-only',lambda:1).snapshot()


@pytest.mark.parametrize('error,count',[(5,1),(0,257)])
def test_native_failure_and_oversize_free_once_then_refuse(monkeypatch,error,count):
    api=WindowsNetworkReadAPI();dll,calls,allocations,freed=fake_api(error,count)
    monkeypatch.setattr(api,'_dll',lambda:dll)
    with pytest.raises((OSError,ValueError)):api.read()
    assert calls==[('IfRow',1)] and len(freed)==1
