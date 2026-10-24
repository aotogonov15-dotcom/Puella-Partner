"""Exact native return may settle a killed bootstrap; ordinary rules unchanged."""
import pytest
from scripts.native_boundary_proof import boundary_proof


def event(kind,pid,t,**kw):
    return dict(kind=kind,pid=pid,time_ns=t,**kw)


def ready(pid,t):
    return event('ready',pid,t,before_pytest=True,before_app=True,before_ctypes=True,isolated=True,no_site=True)


def native_events():
    return [ready(1,1),event('native-created-suspended',1,2,root_pid=10),
            event('child-launched',1,3,native_fixed_fake=True,root_pid=10),ready(11,4),
            event('native-exact-return',1,6,root_pid=10,processes=[[10,100,124],[11,101,124]],created=True,resumed=True,complete=True),
            event('finished',1,7)]


def test_killed_native_bootstrap_requires_separate_exact_return():
    result=boundary_proof(native_events())
    assert result['valid'] and result['ready']==2 and result['finished']==1
    assert result['native_without_finally']==1


@pytest.mark.parametrize('mutation',['missing','incomplete','identity','duplicate','missing_start','ordinary_child'])
def test_unknown_or_unowned_return_is_rejected(mutation):
    events=native_events()
    if mutation=='missing':events.pop(4)
    if mutation=='incomplete':events[4]['complete']=False
    if mutation=='identity':events[4]['processes'][0][1]=0
    if mutation=='duplicate':events[4]['processes'].append(events[4]['processes'][0])
    if mutation=='missing_start':events.pop(2)
    if mutation=='ordinary_child':events.insert(-1,event('child-launched',1,5))
    try: result=boundary_proof(events)
    except ValueError:return
    assert not result['valid']


def test_nested_guarded_descendant_requires_exact_native_custody():
    events=native_events();events[4]['processes'].append([12,102,124])
    events.insert(4,event('child-launched',11,4,child_pid=12));events.insert(5,ready(12,5))
    assert boundary_proof(events)['valid']
    events[5]['pid']=13
    assert not boundary_proof(events)['valid']
