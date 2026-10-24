"""Verify original guarded children plus fixed-native exact-return evidence.

Native children killed before bootstrap finally are accounted by exact custody,
never by a fabricated guard-finished event. Ordinary Popen rules stay unchanged.
"""
from collections import Counter


def boundary_proof(events):
    events=sorted(events,key=lambda e:e['time_ns'])
    groups=[];pending={}
    for event in events:
        key=(event['pid'],event.get('root_pid'))
        if event['kind']=='native-created-suspended':
            if key in pending: raise ValueError('ambiguous native creation')
            pending[key]={'create':event,'starts':[]}
        elif event['kind']=='child-launched' and event.get('native_fixed_fake'):
            if key not in pending:raise ValueError('native start without custody')
            pending[key]['starts'].append(event)
        elif event['kind']=='native-exact-return':
            if not event.get('created'):
                if event.get('processes') or event.get('root_pid') is not None:raise ValueError('false unallocated return')
                continue
            if key not in pending:raise ValueError('native return without creation')
            group=pending.pop(key);group['return']=event
            records=event['processes']
            if (event.get('complete') is not True or not records or
                    any(len(r)!=3 or any(type(v) is not int for v in r) or r[0]<=0 or r[1]<=0 for r in records)
                    or len({r[0] for r in records})!=len(records) or event['root_pid'] not in {r[0] for r in records}
                    or len(group['starts'])!=int(event.get('resumed') is True)):
                raise ValueError('invalid native exact return')
            groups.append(group)
    if pending:raise ValueError('native process return missing')
    ordinary=[]
    for event in events:
        if event['kind'] not in {'ready','finished'}:continue
        matches=[g for g in groups if g['create']['time_ns'] <= event['time_ns'] <= g['return']['time_ns']
                 and event['pid'] in {r[0] for r in g['return']['processes']}]
        if len(matches)>1:raise ValueError('ambiguous native bootstrap identity')
        if matches:
            g=matches[0];g.setdefault(event['kind'],[]).append(event)
        else:ordinary.append(event)
    for group in groups:
        ready=group.get('ready',[]);finished=group.get('finished',[])
        if (len({e['pid'] for e in ready})!=len(ready) or
                any(n>Counter(e['pid'] for e in ready)[pid] for pid,n in Counter(e['pid'] for e in finished).items()) or
                (not group['return']['resumed'] and (ready or finished)) or
                any(not all(e[k] for k in ('before_pytest','before_app','before_ctypes','isolated','no_site')) for e in ready)):
            raise ValueError('native bootstrap guard mismatch')
    ready=[e for e in ordinary if e['kind']=='ready'];finished=[e for e in ordinary if e['kind']=='finished']
    children=0
    for event in events:
        if event['kind']!='child-launched' or event.get('native_fixed_fake'):continue
        matches=[g for g in groups if g['create']['time_ns']<=event['time_ns']<=g['return']['time_ns']
                 and event['pid'] in {r[0] for r in g['return']['processes']}]
        if len(matches)>1:raise ValueError('ambiguous nested native launch')
        if matches:
            if event.get('child_pid') not in {r[0] for r in matches[0]['return']['processes']}:
                raise ValueError('nested child missing exact custody')
        else:children+=1
    valid=(len(ready)==children+1 and Counter(e['pid'] for e in ready)==Counter(e['pid'] for e in finished)
           and all(all(e[k] for k in ('before_pytest','before_app','before_ctypes','isolated','no_site')) for e in ready))
    return dict(valid=valid,ready=sum(e['kind']=='ready' for e in events),
                finished=sum(e['kind']=='finished' for e in events),
                children=sum(e['kind']=='child-launched' for e in events),
                native_return_groups=len(groups),native_suspended_returns=sum(not g['return']['resumed'] for g in groups),
                native_without_finally=sum(len(g.get('ready',[]))-len(g.get('finished',[])) for g in groups),
                violations=sum(e['kind']=='violation' for e in events))
