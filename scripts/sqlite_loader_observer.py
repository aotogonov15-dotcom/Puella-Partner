"""Fixed SQLite diagnostic mechanics. Import is pure; native setup is explicit.

No product admission. The real adapter is unexecuted until a separately approved
manual host invocation supplies all reviewed public runtime pins.
"""
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

from sqlite_observer_contract import REQUESTS, FIXTURE_ROOT, PYTHON_PATH, require_pin_matches, FilePin


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()


class ObservationRefused(ValueError):
    pass


def require(value, message):
    if not value:
        raise ObservationRefused(message)


class StartupCheckpoint:
    """One debug-stopped helper, before its first explicit SQLite request.

    Consumes no module/HANDLE ownership. Facts come from the existing owner;
    self-reported startup alone never authorizes continuation.
    """
    def __init__(self, nonce, clock):
        self.nonce, self.clock = nonce, clock
        self.attempted = False
        self.accepted = None

    def accept(self, reports, snapshot):
        require(not self.attempted, 'startup checkpoint already consumed')
        self.attempted = True
        require(len(reports) == 1, 'only one startup record permitted at checkpoint')
        row = reports[0]
        require(type(row) is dict and set(row) == {'kind','pid','thread','session','at_ns'} and
                row['kind'] == 'startup' and row['session'] == self.nonce and
                type(row['at_ns']) is int and 0 < row['at_ns'] <= self.clock(), 'startup record refused')
        require(type(row['pid']) is int and type(row['thread']) is int and
                row['pid'] == snapshot['pid'] and row['thread'] == snapshot['tid'] and
                snapshot['creation'] > 0 and snapshot['member'] is True and
                snapshot['job_total'] == snapshot['job_active'] == 1 and
                snapshot['direct_wait'] == snapshot['duplicate_wait'] == 258, 'startup owner mismatch')
        self.accepted = dict(startup=dict(row), snapshot=dict(snapshot), accepted_ns=self.clock())

    def before_target(self, snapshot):
        require(self.accepted is not None and snapshot == self.accepted['snapshot'],
                'SQLite image before checkpoint or changed membership')

    def finish(self, reports):
        require(self.accepted is not None and reports and reports[0] == self.accepted['startup'],
                'startup prefix missing/changed')
        require(all(r.get('kind') != 'startup' for r in reports[1:]), 'duplicate startup record')
        require(len(reports) > 1 and reports[1].get('kind') == 'request' and
                reports[1].get('at_ns', 0) >= self.accepted['accepted_ns'], 'request before checkpoint')
        return reports[1:]


def require_startup_ack(startup, ack):
    """Helper must receive the owner's checkpoint before dispatching load 0.

    Covers a missing/misidentified OS initial breakpoint: returning from
    DebugBreak by itself is not permission to issue the first request.
    """
    require(type(ack) is dict and set(ack) == {'startup','snapshot','accepted_ns'} and
            ack['startup'] == startup, 'startup acknowledgement missing/mismatched')
    gate=StartupCheckpoint(startup['session'],lambda:ack['accepted_ns'])
    gate.accept([startup],ack['snapshot'])


class ModuleReferences:
    """Own only successful LoadLibraryExW reference acquisitions, never borrows.

    One returned HMODULE may have several references. Each has its own Release
    receipt. CloseHandle is never used for modules. No retry on unknown acquire.
    """
    def __init__(self, load, free, release_factory, record, *, phase=lambda: None):
        self.load, self.free, self.release_factory, self.record, self.phase = load, free, release_factory, record, phase
        self.refs = []
        self.used = 0
        self.uncertain_acquire = False

    def acquire(self, index):
        require(type(index) is int and index == self.used and index < len(REQUESTS), 'fixed load order refused')
        spec = REQUESTS[index]
        if spec.release_before:
            self.release_all()
        if index == 2:
            self.phase()  # Synthetic READY boundary only; no product READY.
        target = (str(Path(FIXTURE_ROOT)/spec.target) if '/' in spec.target else spec.target)
        self.used += 1  # consumed before dispatch; never refill on any failure
        self.record('request', index=index, target=target, flags=spec.flags)
        slot = dict(value=None, operation=None)
        self.refs.append(slot)  # retained before dispatch/registration may fail
        self.uncertain_acquire = True
        value = self.load(target, None, spec.flags)
        self.uncertain_acquire = False  # known return; zero is known rejection
        require(type(value) is int and value > 0, 'fixed LoadLibraryExW failed')
        slot['value'] = value
        # Ownership receipt precedes formatting/recording the result.
        slot['operation'] = self.release_factory(value, 'FreeLibrary')
        self.record('resolve', index=index, module=value)
        return value

    def release_all(self):
        errors = []
        for slot in reversed(self.refs):
            if slot['value'] is None:
                continue
            try:
                if slot['operation'] is None:
                    slot['operation'] = self.release_factory(slot['value'], 'FreeLibrary')
                operation = slot['operation']
                if operation.state == 'succeeded':
                    continue
                require(operation.state == 'not_attempted', 'module release failed/unknown; no retry')
                operation.run(self.free)
                self.record('free', module=operation.value)
            except BaseException as error:
                errors.append(error)
        require(not self.uncertain_acquire, 'LoadLibraryExW return unknown; preserve process responsibility')
        if errors:
            raise errors[0]


@dataclass(frozen=True)
class ImageFact:
    path: str
    snapshot: tuple
    sha256: str | None


class Images:
    """Receive borrowed debug-event identities; no file/HMODULE owner here."""
    def __init__(self, inspect, expected, *, clock, limit=512):
        self.inspect, self.expected, self.clock, self.limit = inspect, expected, clock, limit
        self.events, self.live = [], {}
        self.pid = None
        self.next_instance = 0

    def observe(self, *, code, pid, base, handle=None):
        require(len(self.events) < self.limit and type(pid) is int and pid > 0, 'image event limit/identity refused')
        if self.pid is None:
            require(code == 3, 'late image observation refused')
            self.pid = pid
        require(pid == self.pid, 'unexpected descendant process')
        require(type(base) is int and base > 0, 'image base unknown')
        when = self.clock()
        if code in (3, 6):
            require(handle is not None and handle != 0, 'image event file HANDLE missing')
            fact = self.inspect(handle)  # same supplied HANDLE, never reopen path
            require(base not in self.live, 'duplicate live image base')
            expected = self.expected.get(Path(fact.path))
            if expected is not None:
                require(fact.snapshot == expected.snapshot and fact.sha256 == expected.sha256,
                        'actual image differs from retained pin')
            self.next_instance += 1
            instance = 'image-' + str(self.next_instance)
            self.live[base] = (instance, fact)
            self.events.append(dict(kind='map', at_ns=when, instance=instance, base=base,
                path=fact.path, snapshot=fact.snapshot, sha256=fact.sha256, targeted=expected is not None))
        elif code == 7:
            require(base in self.live, 'unload without matching map')
            instance, fact = self.live.pop(base)
            self.events.append(dict(kind='unmap', at_ns=when, instance=instance, base=base, path=fact.path))
        else:
            raise ObservationRefused('unexpected image event')


def join(ledger, held, binding, image_events, requests, *, start_ns, end_ns):
    """A-only app-image prefix, plus explicit final negative. Not full closure.

    Raw OS/bootstrap observations stay in the separate record. No fabricated OS
    hashes or OS-provider declarations are fed to the existing correlator.
    """
    native = set(ledger.native)
    selected = [dict(e) for e in image_events if Path(e['path']) in native]
    require(selected and selected[0]['kind'] == 'map', 'requester image evidence missing')
    requester = next((e['instance'] for e in selected if e['kind'] == 'map' and Path(e['path']) == Path(PYTHON_PATH)), None)
    require(requester is not None, 'fixed helper process image missing')
    records, completed, refs = [], [], []
    ready=False
    last_time=start_ns
    helper_thread=None
    for r in requests:
        require(type(r) is dict and r.get('kind') in {'request','resolve','free','ready','finished'}, 'helper report refused')
        when=r.get('at_ns')
        require(type(when) is int and last_time<=when<=end_ns,'helper report time refused')
        last_time=when
        require(r.get('pid')==binding['pid'] and type(r.get('pid')) is int and
                r.get('session')==binding['session'],'helper process/session mismatch')
        require(type(r.get('thread')) is int and r['thread']>0,'helper thread identity missing')
        if helper_thread is None: helper_thread=r['thread']
        require(r['thread']==helper_thread,'unexpected helper request thread')
        if r['kind'] == 'request':
            index = r.get('index')
            require(type(index) is int and index == len(records) and index < 4, 'helper load sequence refused')
            spec = REQUESTS[index]
            require(not spec.release_before or not refs,'module refs not returned before next phase')
            require(index!=2 or ready,'synthetic READY boundary missing')
            target = str(Path(FIXTURE_ROOT)/spec.target) if '/' in spec.target else spec.target
            require(r.get('target') == target and r.get('flags') == spec.flags, 'helper target/flags mismatch')
            records.append(r)
        elif r['kind'] == 'resolve':
            require(type(r.get('index')) is int and r['index'] == len(completed) and
                    r['index'] < len(records), 'helper resolve sequence refused')
            completed.append(r)
            require(type(r.get('module')) is int and r['module']>0,'module return unknown')
            refs.append(r['module'])
        elif r['kind']=='free':
            require(refs and r.get('module')==refs[-1],'unowned/duplicate module release')
            refs.pop()
        elif r['kind']=='ready':
            require(not ready and len(records)==len(completed)==2 and not refs,'synthetic READY boundary misplaced/duplicate')
            ready=True
        elif r['kind']=='finished':
            require(r is requests[-1] and not refs and r.get('used')==4 and
                    r.get('uncertain_acquire') is False and r.get('free_confirmed') is True and
                    r.get('failed') is False,'helper completion/cleanup unknown')
    require(len(records) == len(completed) == 4, 'incomplete four-request sample')
    require(requests[-1]['kind']=='finished','helper completion absent')
    result = []
    for event in selected:
        if event['kind'] == 'map':
            result.append(dict(kind='map', at_ns=event['at_ns'], instance=event['instance'], path=event['path'],
                snapshot=event['snapshot'], sha256=event['sha256'], origin='image-event-handle', os_name=None))
        else:
            result.append(dict(kind='unmap', at_ns=event['at_ns'], instance=event['instance']))
    first_instance=None
    for index, (request, resolve) in enumerate(zip(records, completed)):
        if index == 3:
            continue
        maps = [e for e in selected if e['kind'] == 'map' and e['base'] == resolve['module']
                and e['at_ns'] <= resolve['at_ns'] and not any(u['kind']=='unmap' and u['instance']==e['instance']
                    and u['at_ns'] <= resolve['at_ns'] for u in selected)]
        require(len(maps) == 1, 'returned HMODULE lacks unique live image event')
        actual = maps[0]
        if index==0:
            require(request['at_ns'] < actual['at_ns'], 'first target was already loaded')
            first_instance=actual['instance']
        elif index==1:
            require(actual['instance']==first_instance and actual['at_ns'] < request['at_ns'],
                    'bare request did not reuse the first instance')
        else:
            old_unloads=[e for e in selected if e['kind']=='unmap' and e['instance']==first_instance]
            new_unloads=[e for e in selected if e['kind']=='unmap' and e['instance']==actual['instance']]
            require(actual['instance']!=first_instance and request['at_ns'] < actual['at_ns'] and
                    len(old_unloads)==1 and completed[1]['at_ns'] < old_unloads[0]['at_ns'] < request['at_ns'] and
                    len(new_unloads)==1 and resolve['at_ns'] < new_unloads[0]['at_ns'] < records[3]['at_ns'],
                    'reload requires old unload, new map and final unload')
        result.extend((dict(kind='request', at_ns=request['at_ns'], request=str(index), source=requester,
                            target=request['target'], edge='dynamic', flags=request['flags'], directories=[]),
                       dict(kind='resolve', at_ns=resolve['at_ns'], request=str(index), instance=actual['instance'],
                            reused=actual['at_ns'] < request['at_ns'])))
    # B is intentionally NOT a member of this A-only projection. Do not trim an
    # unexpected early B load into a successful prefix.
    b = Path(FIXTURE_ROOT)/'B/sqlite3.dll'
    b_maps = [e for e in image_events if e['kind']=='map' and Path(e['path']) == b]
    require(len(b_maps)==1 and records[3]['at_ns'] < b_maps[0]['at_ns'] <= completed[3]['at_ns']
            and completed[3]['module']==b_maps[0]['base'], 'final negative image evidence missing')
    require(all(e['at_ns'] < records[3]['at_ns'] for e in selected if Path(e['path']) != Path(PYTHON_PATH)),
            'A load/unload after final negative request')
    result.sort(key=lambda e: e['at_ns'])
    for i,e in enumerate(result,1): e['seq']=i
    pin_sha = dict((str(p),h) for p,_,h in ledger.pins)[str(ledger.ledger_path)]
    raw = canonical(dict(version='puella-loader-observations-v1',binding=binding,ledger_sha256=pin_sha,
        window=dict(start_ns=start_ns,end_ns=end_ns,start='process-create',end='stopped',lost=0),events=result))
    assessment = ledger.correlate_loader_evidence(held,raw,binding=binding)
    # Independently demonstrate rejection of the final B target by the same gate.
    negative = json.loads(raw)
    negative['events'].append(dict(seq=len(result)+1,kind='request',at_ns=records[3]['at_ns'],request='3',
        source=requester,target=records[3]['target'],edge='dynamic',flags=records[3]['flags'],directories=[]))
    # Result events are all before B except the requester lifecycle. Use a fresh
    # stopped prefix to keep the negative about declaration, not event ordering.
    negative['events'] = [e for e in negative['events'] if e['at_ns'] <= records[3]['at_ns']]
    for i,e in enumerate(negative['events'],1): e['seq']=i
    try:
        ledger.correlate_loader_evidence(held,canonical(negative),binding=binding)
    except ValueError as error:
        require(str(error)=='undeclared absolute image request', 'negative refused for an unexpected reason')
    else:
        raise ObservationRefused('negative B request incorrectly accepted')
    return raw, assessment
