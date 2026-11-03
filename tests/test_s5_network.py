"""No native sockets: construction failures must never become close evidence."""
from threading import Event
from time import monotonic
import ssl

import httpcore
import pytest

from app.llm.control import StreamControl
from app.llm.http_client import HttpResponsesClient
from app.llm.credentials import MemoryCredential
from app.llm.responses import ClientOptions, LLMFailure, build_payload
from app.s4.budget import TrialBudget
from app.s4.plan import TrialPlan
from app.s5.execution import _S5Transport, _ExecutionPlan, _S5Client
from app.s5.network import WitnessedNativeBackend, NativeConstructionUnconfirmed


class RawStream(httpcore.NetworkStream):
    def __init__(self, *, tls_failure=False, close_failure=False):
        self.tls_failure=tls_failure
        self.close_failure=close_failure
        self.close_calls=0
        self.writes=[]
    def read(self, max_bytes,timeout=None):
        return b""
    def write(self, data,timeout=None):
        self.writes.append(data)
    def start_tls(self, context,server_hostname=None,timeout=None):
        assert context.check_hostname and context.verify_mode==ssl.CERT_REQUIRED
        if self.tls_failure:
            raise httpcore.ConnectError("synthetic-construction-fault")
        return self
    def get_extra_info(self,info):
        return None
    def close(self):
        self.close_calls+=1
        if self.close_failure:
            raise OSError("synthetic-close-fault")


class AllocatedThenFailed(httpcore.NetworkBackend):
    def __init__(self):
        self.raw=RawStream()
    def connect_tcp(self,*args,**kwargs):
        # Model a socket retained by a native exception before stream publication.
        raise httpcore.ConnectError("synthetic-post-allocation-fault")


def test_pre_return_tcp_error_is_sticky_without_inventing_close_evidence():
    native=AllocatedThenFailed()
    backend=WitnessedNativeBackend(inner=native)
    with pytest.raises(httpcore.ConnectError):
        backend.connect_tcp("api.openai.com",443,timeout=1)
    assert backend.construction_unconfirmed and native.raw.close_calls==0
    with pytest.raises(NativeConstructionUnconfirmed):
        backend.assert_resources_closed()
    assert backend.construction_unconfirmed


@pytest.mark.parametrize("close_failure",[False,True])
def test_tls_error_remains_unknown_even_if_old_returned_stream_closes(close_failure):
    raw=RawStream(tls_failure=True,close_failure=close_failure)
    class Backend(httpcore.NetworkBackend):
        def connect_tcp(self,*args,**kwargs):
            return raw
    backend=WitnessedNativeBackend(inner=Backend())
    stream=backend.connect_tcp("api.openai.com",443,timeout=1)
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    with pytest.raises(httpcore.ConnectError):
        stream.start_tls(context,"api.openai.com",timeout=1)
    if close_failure:
        with pytest.raises(OSError):
            stream.close()
    else:
        stream.close()
    with pytest.raises(NativeConstructionUnconfirmed):
        backend.assert_resources_closed()
    assert raw.close_calls==1


def test_returned_streams_require_explicit_normal_close():
    raw=RawStream()
    class Backend(httpcore.NetworkBackend):
        def connect_tcp(self,*args,**kwargs):
            return raw
    backend=WitnessedNativeBackend(inner=Backend())
    tcp=backend.connect_tcp("api.openai.com",443,timeout=1)
    tls=tcp.start_tls(ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT),"api.openai.com",timeout=1)
    assert not backend.construction_unconfirmed
    with pytest.raises(RuntimeError):
        backend.assert_resources_closed()
    tls.close()
    with pytest.raises(RuntimeError):
        backend.assert_resources_closed()
    tcp.close()
    backend.assert_resources_closed()
    assert raw.close_calls==2


def test_client_cannot_confirm_physical_exit_after_native_construction_error():
    plan=_ExecutionPlan()
    budget=TrialBudget(plan)
    reservation=budget.reserve(0,plan.request(0))
    backend=WitnessedNativeBackend(inner=AllocatedThenFailed())
    control=StreamControl(Event(),monotonic()+10)
    client=HttpResponsesClient(ClientOptions(10),
        credential_source=lambda: MemoryCredential("synthetic-native-credential"),
        transport_factory=lambda c,t: _S5Transport(c,backend,budget,reservation))
    client.bind_control(control)
    with pytest.raises(LLMFailure):
        client.create(**build_payload(plan.request(0)))
    for operation in (client.close,client.retry_close):
        with pytest.raises(RuntimeError):
            operation()
    assert budget.post_attempt_count==1 and budget.reserved_count==1
    assert not client.transport.closed and backend.construction_unconfirmed
    with pytest.raises(Exception):
        budget.reserve(1,plan.request(1))
    # Direct-client fault probe has no worker owner: restore only its log filter
    # for test isolation, without pretending the native witness became closed.
    client.private_logs.close()




def test_successful_construction_is_not_reported_as_failed_while_call_is_running():
    backend=None
    class Backend(httpcore.NetworkBackend):
        def connect_tcp(self,*args,**kwargs):
            assert backend.construction_unconfirmed is True
            assert backend.construction_failed is False
            return RawStream()
    backend=WitnessedNativeBackend(inner=Backend())
    stream=backend.connect_tcp("api.openai.com",443,timeout=1)
    assert not backend.construction_unconfirmed and not backend.construction_failed
    stream.close()
    backend.assert_resources_closed()
