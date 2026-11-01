"""The new consent route enters the EXISTING Native/app test graph."""
import hashlib
import time

from test_tts_service import service_factory
from test_personal_local_connection import connection_config,approval
from test_personal_local_consent import environment,COMMIT
from app.services.personal_local_consent import ConsentNamespace,ConsentSubject,ConsentSession


def confirmed(config,spec):
    root=config.root_path
    local=root.parent/(root.name+'-consent-local');local.mkdir()
    env=environment(local);ns=ConsentNamespace.provision_fixture(env)
    subject=ConsentSubject.capture_fixture(config,spec,ns,approved_commit=COMMIT,
        approval_id=hashlib.sha256(config.trial_id.encode()).hexdigest()[:32])
    receipt=ConsentSession.begin_fixture(subject,ns).confirm_fixture()
    return receipt


def factory(root,**options):
    config=connection_config(root,trial_id='consent-'+hashlib.sha256(str(root).encode()).hexdigest()[:24],**options)
    spec=approval(config,not_after=time.monotonic()+300)
    receipt=confirmed(config,spec)
    launch=receipt.issue_fake(config,spec)
    return launch._state['approval'],launch


def test_consent_strict_native_protocol_and_return(qapp,service_factory,tmp_path,monkeypatch):
    import test_personal_local_authority_integration as existing
    monkeypatch.setattr(existing,'issued',factory)
    existing.test_issued_native_child_handshake_and_single_generation(qapp,service_factory,tmp_path,monkeypatch,'none')


def test_consent_revoke_queue_keeps_wav_and_owner(qapp,service_factory,tmp_path,monkeypatch):
    import test_personal_local_authority_integration as existing
    def issued(root,**options):
        token,launch=factory(root,**options)
        monkeypatch.setattr(token,'revoke',token._state['source']._state['consent'].revoke)
        return token,launch
    monkeypatch.setattr(existing,'issued',issued)
    existing.test_issued_cancel_or_revoke_does_not_abandon_wav_or_owner(qapp,service_factory,tmp_path,monkeypatch,'queue')


def test_consent_gui_save_wav_appclose(qapp,tmp_path,monkeypatch):
    import test_personal_local_authority as issuer
    import test_personal_local_connection_integration as existing
    from app.services.tts_native_resources import _NativeResources
    def authorize(config,spec):return confirmed(config,spec).issue_approval_fake(config,spec)
    monkeypatch.setattr(issuer,'authorize',authorize)
    # Keep only existing numeric phase metrics if the reused test fails;
    # do not add waits, change deadlines or dump launch/config/payload state.
    observed=[];original=_NativeResources.startup_metrics
    def metrics(owner):
        value=original(owner);observed[:]=[tuple(value.items())];return value
    monkeypatch.setattr(_NativeResources,'startup_metrics',metrics)
    try:existing.test_gui_no_audio_device_save_validate_release_and_close(qapp,tmp_path,True)
    except AssertionError as error:
        raise AssertionError(('existing GUI assertion; startup metrics',observed)) from error
