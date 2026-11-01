"""Existing supervised Native owner and app foundation, strict synthetic child."""
import pytest
from test_tts_service import service_factory
from test_personal_local_authority import source_store
from test_personal_local_network import issued


@pytest.mark.parametrize('boundary',['create','resume'])
def test_network_change_at_native_boundary_keeps_owner(qapp,service_factory,tmp_path,monkeypatch,boundary):
    from app.services.tts_native_resources import _NativeResources
    import test_personal_local_authority_integration as existing
    def factory(root,**options):
        token,launch,model,condition=issued(root,**options)
        # Existing test injects token.revoke exactly at the Native boundary;
        # substitute synthetic adapter reconnection, not a different timer.
        monkeypatch.setattr(token,'revoke',model.reconnect)
        return token,launch
    monkeypatch.setattr(existing,'issued',factory)
    existing.test_issued_boundary_failure_keeps_original_owner(qapp,service_factory,tmp_path,monkeypatch,boundary)


def test_network_strict_protocol_and_physical_return(qapp,service_factory,tmp_path,monkeypatch):
    import test_personal_local_authority_integration as existing
    def factory(root,**options):
        token,launch,model,condition=issued(root,**options)
        return token,launch
    monkeypatch.setattr(existing,'issued',factory)
    existing.test_issued_native_child_handshake_and_single_generation(qapp,service_factory,tmp_path,monkeypatch,'none')


def test_reconnection_at_generate_keeps_wav_and_owner(qapp,service_factory,tmp_path,monkeypatch):
    import test_personal_local_authority_integration as existing
    def factory(root,**options):
        token,launch,model,condition=issued(root,**options)
        monkeypatch.setattr(token,'revoke',model.reconnect)
        return token,launch
    monkeypatch.setattr(existing,'issued',factory)
    existing.test_issued_cancel_or_revoke_does_not_abandon_wav_or_owner(qapp,service_factory,tmp_path,monkeypatch,'wire')


def test_network_gui_save_wav_appclose(qapp,tmp_path,monkeypatch):
    import test_personal_local_authority as issuer
    import test_personal_local_connection_integration as existing
    from app.services.personal_local_authority import TrialExecutionApproval
    from app.services.personal_local_network import TrialNetworkCondition,NetworkIsolationObserver
    from test_personal_local_network import NetworkModel
    def authorize(config,spec):
        condition=TrialNetworkCondition.capture_fixture(config,spec,NetworkIsolationObserver.fixture(NetworkModel()))
        return TrialExecutionApproval.synthetic(config,spec,source=issuer.source_for(config,spec),network=condition)
    monkeypatch.setattr(issuer,'authorize',authorize)
    existing.test_gui_no_audio_device_save_validate_release_and_close(qapp,tmp_path,True)
