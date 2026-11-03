"""Resource failure probes: registry/socket dependencies are synthetic."""
from dataclasses import replace
from app.llm.http_offline import SyntheticBackend,SyntheticNetworkStream
from app.normal.controller import _SyntheticRegistry,synthetic_backend
from app.normal.runtime import Runtime
from test_normal_controller import normal,no_native_io,settle,rows
from test_s1_gui import wait

def test_known_close_failure_retries_same_resource_without_new_http(qapp,normal):
    fault=[True]
    closes,backends=[],[]
    class Stream(SyntheticNetworkStream):
        def close(self):
            closes.append(1)
            if fault[0]:
                raise OSError("synthetic-close")
            super().close()
    class Backend(SyntheticBackend):
        def connect_tcp(self,*args,**kwargs):
            stream=Stream(self.wire)
            self.streams.append(stream)
            return stream
    def factory(request,control):
        backend=Backend()
        backends.append(backend)
        return backend
    normal.releases.append(lambda:fault.__setitem__(0,False))
    c=normal(backend_factory=factory)
    assert c.send("close fault")
    wait(qapp,lambda:c.can_retry_cleanup and c.active.terminal_saved,timeout=5)
    assert closes==[1] and len(backends)==1 and not c.active.worker.physically_finished
    fault[0]=False
    assert c.retry()
    settle(qapp,c)
    assert closes==[1,1] and len(backends)==1 and c.session_requests_used==1
    assert rows(c)[0][0]=="SUCCEEDED"

def test_guard_revoked_after_save_never_reads_key_or_leaves_pending_usage(qapp,normal):
    checks,reads=[],[]
    def guard():
        checks.append(1)
        if len(checks)>=3:
            raise RuntimeError("revoked")
    class Registry(_SyntheticRegistry):
        @staticmethod
        def QueryValueEx(handle,name):
            reads.append(1)
            return "synthetic-private-token",1
    runtime=Runtime(guard=guard,registry_factory=Registry,backend_factory=synthetic_backend)
    c=normal(mode="openai",runtime=runtime)
    assert c.enable_api() and c.send("revocation")
    settle(qapp,c)
    assert not reads and rows(c)[0][0]=="FAILED"
    assert c.session_requests_used==1
    assert c.usage_ledger.summary()["pending_count"]==0
    assert c.usage_ledger.summary()["unknown_cost_count"]==1

def test_worker_allocation_failure_finishes_usage_unknown(qapp,normal,monkeypatch):
    import app.normal.controller as implementation
    def failed(*args,**kwargs):
        raise RuntimeError("synthetic-worker-allocation")
    monkeypatch.setattr(implementation,"ResponsesGeneration",failed)
    c=normal()
    assert c.send("allocation failure")
    settle(qapp,c)
    assert rows(c)[0][0]=="FAILED" and c.session_requests_used==1
    assert c.usage_ledger.summary()["pending_count"]==0
    assert c.usage_ledger.summary()["unknown_cost_count"]==1

def test_usage_files_exclude_conversation_profile_and_credentials(qapp,normal):
    c=normal()
    assert c.save_character(replace(c.catalog.profiles[0],detailed_prompt="synthetic-private-persona-needle"))
    assert c.send("synthetic-private-user-needle")
    settle(qapp,c)
    assert rows(c)[0][0]=="SUCCEEDED"
    data=b"".join(p.read_bytes() for p in (c.storage.target.root/"usage").glob("*.json"))
    for secret in (b"synthetic-private-persona-needle",b"synthetic-private-user-needle",b"synthetic-normal-private-token"):
        assert secret not in data
