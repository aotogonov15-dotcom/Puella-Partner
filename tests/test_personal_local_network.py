"""Synthetic whole-PC disconnect observations; never query/change real networking."""
import copy
from dataclasses import replace
import hashlib
import json
import time
from types import SimpleNamespace

import pytest

from app.services.personal_local_network import (AdapterFact, RouteFact, NetworkInventory, COVERAGE,
    NetworkIsolationObserver, TrialNetworkCondition)
from app.services.personal_local_authority import TrialExecutionApproval, source_key, REAL
from app.services.personal_local_trial import PersonalLocalRealTrialLaunch, ENVELOPE
from test_personal_local_authority import source_store, source_for
from test_personal_local_connection import connection_config, approval


class NetworkModel:
    def __init__(self):
        self.adapters = (AdapterFact(1, 1, '1'*32, 24, 1, 1),
            AdapterFact(2, 2, '2'*32, 6, 2, 2),  # Wired/USB fixture.
            AdapterFact(3, 3, '3'*32, 71, 2, 2),  # Wireless fixture.
            AdapterFact(4, 4, '4'*32, 131, 2, 6))  # Virtual/VPN/hidden fixture.
        self.routes = (RouteFact(1, 1, '127.0.0.0', 8, '0.0.0.0', True),
                       RouteFact(1, 1, '::1', 128, '::', True))
        self.coverage = COVERAGE;self.sequence = 0;self.error = False;self.replay = False;self.after_read = None

    def read(self):
        if self.error:raise OSError('synthetic network observation UNKNOWN')
        if not self.replay:self.sequence += 1
        result = NetworkInventory(self.sequence, self.adapters, self.routes, self.coverage)
        if self.after_read is not None:self.after_read()
        return result

    def reconnect(self):self.adapters = (*self.adapters[:1], replace(self.adapters[1], admin=1, oper=1), *self.adapters[2:])


def prepared(root):
    config = connection_config(root, trial_id='network-'+hashlib.sha256(str(root).encode()).hexdigest()[:20])
    spec = approval(config, not_after=time.monotonic()+300)
    model = NetworkModel();observer = NetworkIsolationObserver.fixture(model)
    condition = TrialNetworkCondition.capture_fixture(config, spec, observer)
    return config, spec, model, observer, condition


def issued(root, **options):
    config = connection_config(root, trial_id='network-'+hashlib.sha256(str(root).encode()).hexdigest()[:20], **options)
    spec = approval(config, not_after=time.monotonic()+300)
    model = NetworkModel()
    condition = TrialNetworkCondition.capture_fixture(config, spec, NetworkIsolationObserver.fixture(model))
    token = TrialExecutionApproval.synthetic(config, spec, source=source_for(config, spec), network=condition)
    launch = PersonalLocalRealTrialLaunch.from_approval(token)
    return token, launch, model, condition


@pytest.mark.parametrize('fault', ['connected', 'oper-only', 'coverage', 'new', 'missing', 'unknown',
    'replay', 'duplicate', 'route', 'ipv6-route', 'route-unknown', 'clock-slow', 'clock-rollback', 'between-reads'])
def test_fresh_full_inventory_or_terminal_refusal(fault):
    model = NetworkModel();clock = [5.0]
    observer = NetworkIsolationObserver.fixture(model, clock=lambda:clock[0])
    original = observer.snapshot();before = model.adapters
    if fault == 'connected':model.reconnect()
    elif fault == 'oper-only':model.adapters = (*before[:1], replace(before[1], admin=1), *before[2:])
    elif fault == 'coverage':model.coverage = COVERAGE-{'hidden'}
    elif fault == 'new':model.adapters += (AdapterFact(5, 5, '5'*32, 6, 2, 2),)
    elif fault == 'missing':model.adapters = before[:-1]
    elif fault == 'unknown':model.error = True
    elif fault == 'replay':model.replay = True
    elif fault == 'duplicate':model.adapters += (before[1],)
    elif fault == 'route':model.routes += (RouteFact(2, 2, '0.0.0.0', 0, '192.0.2.1', False),)
    elif fault == 'ipv6-route':model.routes += (RouteFact(4, 4, '::', 0, '2001:db8::1', False),)
    elif fault == 'route-unknown':model.routes += (RouteFact(99, 99, '::1', 128, '::', True),)
    elif fault == 'clock-slow':model.after_read = lambda:clock.__setitem__(0, clock[0]+1)
    elif fault == 'clock-rollback':clock[0] = 4
    else:model.after_read = lambda:setattr(model, 'adapters', before[:-1])
    with pytest.raises((ValueError, OSError)):observer.snapshot()
    model.adapters = before;model.coverage = COVERAGE;model.error = model.replay = False;model.after_read = None
    clock[0] = 5
    with pytest.raises(ValueError):observer.snapshot()  # Restoring the PC cannot restore this condition.
    assert len(original) == 64


@pytest.mark.parametrize('coverage', [COVERAGE-{'physical'}, COVERAGE-{'virtual'}, COVERAGE-{'usb-tether'},
                                    COVERAGE-{'all-compartments'}, COVERAGE-{'ipv4'}, COVERAGE-{'ipv6'}])
def test_initial_incomplete_enumeration_never_establishes_isolation(coverage):
    model = NetworkModel();model.coverage = coverage
    with pytest.raises(ValueError):NetworkIsolationObserver.fixture(model).snapshot()


def test_native_observations_and_unregistered_copies_are_not_fixture_authority(tmp_path):
    config, spec, model, observer, condition = prepared(tmp_path)
    native = NetworkIsolationObserver.native()  # Deferred: no native reads.
    with pytest.raises(ValueError):TrialNetworkCondition.capture_fixture(config, spec, native)
    with pytest.raises(ValueError):NetworkIsolationObserver.fixture(native)
    with pytest.raises(ValueError):TrialNetworkCondition.capture_fixture(config, spec, copy.copy(observer))
    with pytest.raises(ValueError):TrialNetworkCondition.capture_fixture(config, spec, observer)
    with pytest.raises(ValueError):source_key(REAL)
    assert not copy.copy(condition).current(object())


def test_single_binding_immutable_target_and_no_internal_budget_reconsumption(tmp_path, source_store, monkeypatch):
    config, spec, model, observer, condition = prepared(tmp_path)
    source = source_for(config, spec);reservations = []
    reserve = source.reserve
    def reserved(*args):reservations.append(True);return reserve(*args)
    monkeypatch.setattr(source, 'reserve', reserved)
    token = TrialExecutionApproval.synthetic(config, spec, source=source, network=condition)
    launch = PersonalLocalRealTrialLaunch.from_approval(token)
    before = model.sequence
    for _ in range(3):assert token.current(launch) and launch.admitted()
    assert model.sequence > before and reservations == [True]
    assert json.loads((config.root_path/ENVELOPE).read_bytes())['network_sha256'] == condition._state['digest']
    with pytest.raises(ValueError):condition.bind(token, config, spec)
    with pytest.raises(ValueError):PersonalLocalRealTrialLaunch.from_approval(token)
    model.reconnect();assert not launch.admitted()
    assert not launch.begin_worker(object())


@pytest.mark.parametrize('change', ['root', 'trial', 'spec', 'copy'])
def test_condition_not_transferable_or_self_issued(tmp_path, source_store, change):
    config, spec, model, observer, condition = prepared(tmp_path/'first')
    if change == 'root':
        config = connection_config(tmp_path/'other', trial_id=config.trial_id);spec = approval(config)
    elif change == 'trial':
        config = replace(config, trial_id=config.trial_id+'x');spec = approval(config)
    elif change == 'spec':spec = replace(spec, not_after=spec.not_after+1)
    else:condition = copy.copy(condition)
    with pytest.raises(ValueError):
        TrialExecutionApproval.synthetic(config, spec, source=source_for(config, spec), network=condition)
    assert not (config.root_path/ENVELOPE).exists()


def test_consent_existing_reservation_and_network_gate(tmp_path):
    from test_personal_local_consent import case, receipt_for
    env, ns, config, spec, subject = case(tmp_path)
    model = NetworkModel();condition = TrialNetworkCondition.capture_fixture(config, spec, NetworkIsolationObserver.fixture(model))
    launch = receipt_for(env, ns, config, spec, subject).issue_fake(config, spec, network=condition)
    assert launch.admitted()
    model.error = True
    assert not launch.admitted()
    assert (ns.path/'consumption'/subject.approval_id/'source-reservation.json').exists()


def test_current_native_witness_and_cleanup_survive_isolation_loss(tmp_path, source_store):
    from app.services.tts_native_resources import _NativeResources
    token, launch, model, condition = issued(tmp_path)
    launch._state['session_id'] = 'session'
    process = SimpleNamespace(resources=None)
    assert launch.begin_worker(process) and launch.claim_native_start(process)
    owner = _NativeResources(local_launch=launch);process.resources = owner
    assert launch.bind_native(process, owner)
    scope = launch.verification_scope(lambda:False);scope.__enter__()
    assert launch.native_current(owner, require_lease=True)
    model.reconnect()
    assert not launch.native_current(owner, require_lease=True)
    assert owner.write(b'{}\n') == -1
    owner.stop();assert owner._stop.is_set()
    # This unit checks release on the original creator thread, not a process ACK.
    scope.__exit__(None, None, None)
    assert scope.closed and 'lease_scope' not in launch._state


@pytest.mark.parametrize('gate',['request','resume','wire','started'])
def test_existing_effect_boundary_reads_again_without_permitting_effect(tmp_path,source_store,monkeypatch,gate):
    import test_personal_local_source as existing
    model_holder=[]
    def factory(root):
        token,launch,model,condition=issued(root);model_holder.append(model)
        return token,launch
    monkeypatch.setattr(existing,'issued',factory)
    with existing.native_witness(tmp_path) as (token,launch,owner,scope):
        model=model_holder[0]
        launch._state['handoff_ready']=True
        assert owner.verification_current(launch) and owner.start_delivery_current()
        request=SimpleNamespace(kind='preload',character_session_mode='explicit',lifecycle_owner_id='session')
        assert launch.request(request,consume=True) and launch.request(request,consume=True)
        model.reconnect()
        if gate=='request':assert not launch.request(request)
        elif gate=='started':assert not owner.accept_started_delivery()
        elif gate=='resume':
            owner._resumed=False;owner._resume_ready=True
            owner._validate=lambda *args:True;owner._command=();owner._cwd=tmp_path;owner._environment={}
            owner.resume(lambda:True)
            assert not owner._resumed and owner._stop.is_set()
        else:
            calls=[]
            pipe=SimpleNamespace(parent=True,pending=False,eof=False,kind=None,poll=lambda:None,issue=lambda data:calls.append(True))
            owner._created=True  # Match the actual post-create pipe state.
            owner._input=b'synthetic-no-payload';owner._write_offset=0
            owner._pipe_io('stdin',pipe)
            assert calls==[] and owner._stop.is_set()
        assert not launch.admitted()
        owner.stop();assert owner._stop.is_set()


def test_isolation_loss_does_not_erase_unknown_creator_release(tmp_path,source_store):
    token,launch,model,condition=issued(tmp_path)
    scope=launch.verification_scope(lambda:False);scope.__enter__()
    original=scope.manager
    class Unknown:
        def __exit__(self,*error):
            original.__exit__(*error)
            raise OSError('synthetic lease release UNKNOWN')
    scope.manager=Unknown();model.reconnect()
    assert not launch.admitted()
    with pytest.raises(OSError):scope.__exit__(None,None,None)
    assert launch._state['lease_scope'] is scope and not launch._state['lease']
