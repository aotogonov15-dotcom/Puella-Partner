"""Fixture-only source consumption using the existing external registry/writer.

Disk records are negative replay evidence, never grants. Real source provisioning
and trust are deliberately absent. No conversation database or cleanup owner.
"""
from contextlib import closing
import hashlib
import json
import os
import re
import sqlite3
import threading
import weakref

from app.smoke.authority import OfflineAuthority,identity
from app.smoke.budget import RequestBudget
from app.smoke.paths import normalized_absolute, check_path
from app.services.personal_local_trial import _TrialState, _ISSUED, _ISSUED_LOCK


class _SourceAuthority(OfflineAuthority):
    kind = 'personal-local-synthetic-source-v1'
    _base_kind = kind

    @classmethod
    def _root(cls):
        # Only a fixture ledger. There is NO real path/provider or configurable
        # authority directory in the reviewed execution domain.
        return normalized_absolute(os.environ['PUELLA_NATIVE_FIXTURE_ROOT']) / 'personal-local-source-v1'


def _bytes(value):
    return RequestBudget._bytes(value)


def _binding(approval_id, config, spec,authority=_SourceAuthority,consent_digest=None):
    from dataclasses import asdict
    result=dict(kind=authority.kind, approval_id=approval_id, trial_id=config.trial_id,
                config_sha256=hashlib.sha256(config.to_bytes()).hexdigest(),
                spec_sha256=hashlib.sha256(_bytes(asdict(spec))).hexdigest())
    if consent_digest is not None:result['consent_sha256']=consent_digest
    return result


def _registered(source):
    with _ISSUED_LOCK:
        ref = _ISSUED.get(source)
        return ref is not None and ref() is source._state


def _anchor(root):
    # Called after the full canonical _base validation. These are immutable
    # expected identities, NOT a cached positive currentness decision.
    marker=root/'authority.json'
    if marker.stat().st_size>4096:raise ValueError('source anchor refused')
    return (marker.read_bytes(),identity(root.parent),identity(root),identity(root/'registry.sqlite3'))


def _anchor_current(root,expected):
    # Same fixed canonical path, no aliases, same parent/directory/database
    # objects and exact marker, on EVERY check. Avoid repeated Win32 canonical
    # name discovery inside the Native event pump; do not cache a True result.
    marker=root/'authority.json'
    check_path(marker)
    return (identity(root.parent)==expected[1] and identity(root)==expected[2]
            and identity(root/'registry.sqlite3')==expected[3]
            and marker.stat().st_size<=4096 and marker.read_bytes()==expected[0])


def _records(connection,authority=_SourceAuthority):
    """Same registry lock/schema/identity, plus exact source-specific artifacts.

    Directory without row (crash/UNKNOWN), row without directory/record, pending,
    damage or extra artifacts poison the ledger; never repair or infer unused.
    """
    rows = connection.execute('SELECT trial_id,root,preparation FROM trials').fetchall()
    if len(rows) > 256:
        raise ValueError('source reservation capacity exhausted')
    for approval_id, root, raw in rows:
        record = json.loads(raw)
        fields={'kind','approval_id','trial_id','config_sha256','spec_sha256'}
        if authority is not _SourceAuthority:fields.add('consent_sha256')
        if (set(record) != fields
                or record['kind'] != authority.kind or record['approval_id'] != approval_id
                or any(type(record[k]) is not str or re.fullmatch('[0-9a-f]{64}', record[k]) is None
                       for k in ('config_sha256','spec_sha256',*(['consent_sha256'] if 'consent_sha256' in fields else [])))
                or _bytes(record).decode() != raw):
            raise ValueError('source reservation mismatch')
        directory = authority._root() / approval_id
        check_path(directory)
        if {p.name for p in directory.iterdir()} != {'source-reservation.json'}:
            raise ValueError('source reservation UNKNOWN')
        path = directory / 'source-reservation.json'
        check_path(path)
        if path.stat().st_size > 4096 or path.read_bytes() != raw.encode():
            raise ValueError('source reservation not confirmed')
    return rows


class SyntheticApprovalSource:
    """Registered source object, not caller JSON or a restorable disk capability."""
    def __init__(self, *args, **kwargs):
        raise ValueError('fixture source factory required')

    @classmethod
    def provision_fixture(cls):
        """Explicit test setup only; never called by issue, reopen or current."""
        _SourceAuthority.provision_new()

    @classmethod
    def approve(cls, config, spec, *, approval_id,consent=None):
        # The existing exact fixed-Fake validation runs BEFORE any ledger I/O.
        from app.services.personal_local_authority import validate_synthetic
        validate_synthetic(config, spec)
        if type(approval_id) is not str or re.fullmatch('[0-9a-f]{32}', approval_id) is None:
            raise ValueError('stable source approval identity required')
        authority=_SourceAuthority;digest=None;lock=threading.RLock()
        if consent is not None:
            from app.services.personal_local_consent import ConsentReceipt,_registered as registered
            if not registered(consent,ConsentReceipt):raise ValueError('registered fixture consent required')
            lock=consent._lock
        with lock:
            if consent is not None:
                consent._state['namespace'].validate()
                authority=consent._state['namespace']._authority
                digest=consent._state['digest']
            authority._base()  # No implicit initialization after loss/damage.
            result = object.__new__(cls)
            result._lock = lock
            result._state = _TrialState(binding=_binding(approval_id,config,spec,authority,digest),
                root=config.root, ledger=str(authority._root()), anchor=_anchor(authority._root()),
                authority=authority,consent=consent,revoked=False,reserved=False)
            if consent is not None:consent.bind_source(result,config,spec,approval_id)
            with _ISSUED_LOCK:_ISSUED[result] = weakref.ref(result._state)
            return result

    def reserve(self, config, spec):
        if type(self) is not SyntheticApprovalSource or not _registered(self):
            raise ValueError('registered synthetic source required')
        with self._lock:
            state = self._state
            authority=state['authority']
            if (not self.valid_for(config,spec)):
                state['revoked'] = True
                raise ValueError('source approval already consumed or mismatched')
            # In-process UNKNOWN is terminal even if storage was inaccessible.
            state['revoked'] = True
            with authority.registry() as connection:
                rows = _records(connection,authority)
                approval_id = state['binding']['approval_id']
                if len(rows) >= 256 or any(row[0] == approval_id or row[1] == config.root
                        or json.loads(row[2])['trial_id'] == config.trial_id for row in rows):
                    raise ValueError('source approval already consumed')
                directory = authority._root() / approval_id
                # Irreversible intent precedes fallible publication/COMMIT.
                # Existing registry detects an orphan even after SQL rollback.
                consent=state['consent']
                if consent is not None:consent.check_reservation_security(creating=True)
                with authority._new_base(directory):
                    RequestBudget._publish(directory / 'source-reservation.json', state['binding'])
                    if consent is not None:consent.check_reservation_security()
                    connection.execute('INSERT INTO trials VALUES (?,?,?)',
                        (approval_id,config.root,_bytes(state['binding']).decode()))
                    connection.commit()
                    authority._base()
                    if (approval_id,config.root,_bytes(state['binding']).decode()) not in _records(connection,authority):
                        raise ValueError('source reservation commit UNKNOWN')
            state['reserved'], state['revoked'] = True, False

    def valid_for(self, config, spec):
        if type(self) is not SyntheticApprovalSource or not _registered(self):
            return False
        with self._lock:
            state = self._state
            consent=state['consent'];authority=state['authority']
            return (not state['revoked'] and not state['reserved']
                    and (consent is None or consent.current(self))
                    and state['root'] == config.root and state['ledger'] == str(authority._root())
                    and state['binding'] == _binding(state['binding']['approval_id'],config,spec,authority,
                        None if consent is None else consent._state['digest']))

    def current(self):
        if type(self) is not SyntheticApprovalSource or not _registered(self):
            return False
        with self._lock:
            state = self._state
            if state['revoked'] or not state['reserved']:
                return False
            try:
                authority=state['authority'];consent=state['consent']
                if consent is not None and not consent.current(self):raise ValueError('consent expired or UNKNOWN')
                root=authority._root()
                if state['ledger'] != str(root):
                    raise ValueError('source location changed')
                if not _anchor_current(root,state['anchor']):
                    raise ValueError('source anchor changed')
                # Read-only, no repair, reservation, retry or lock wait at an
                # internal boundary. Durable consumption is performed once.
                uri = (root / 'registry.sqlite3').as_uri() + '?mode=ro'
                with closing(sqlite3.connect(uri,uri=True,timeout=0)) as connection:
                    row = connection.execute('SELECT root,preparation FROM trials WHERE trial_id=?',
                        (state['binding']['approval_id'],)).fetchall()
                if row != [(state['root'],_bytes(state['binding']).decode())]:
                    raise ValueError('source reservation lost')
                directory = root / state['binding']['approval_id']
                check_path(directory)
                if {p.name for p in directory.iterdir()} != {'source-reservation.json'}:
                    raise ValueError('source reservation UNKNOWN')
                path = directory / 'source-reservation.json'
                check_path(path)
                if path.stat().st_size > 4096 or path.read_bytes() != _bytes(state['binding']):
                    raise ValueError('source reservation changed')
                if authority._root()!=root:
                    raise ValueError('source location changed')
                return True
            except Exception:
                state['revoked'] = True
                return False
