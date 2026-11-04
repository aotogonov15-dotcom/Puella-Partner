"""Normal conversation owner: real Qt/SQLite with synthetic HTTP/registry only."""
from dataclasses import replace
from pathlib import Path
import json
import socket
import sqlite3

from PySide6.QtCore import QCoreApplication, QEvent, Qt

import pytest

from app.normal.catalog import Catalog
from app.normal.controller import NormalController, synthetic_backend, _SyntheticRegistry
from app.normal.runtime import Runtime
from app.normal.settings import AppSettings, Preferences
from app.normal.storage import NormalTarget, normal_storage
from app.s1.storage import conversation_title
from app.services.conversation_schema import _valid_title
from test_s1_gui import wait


@pytest.fixture(autouse=True)
def no_native_io(monkeypatch):
    def denied(*args,**kwargs):
        raise AssertionError("real network or credential read forbidden")
    for name in ("create_connection","getaddrinfo"):
        monkeypatch.setattr(socket,name,denied)
    monkeypatch.setattr(socket.socket,"connect",denied)
    monkeypatch.setattr(socket.socket,"connect_ex",denied)
    import winreg
    for name in ("OpenKey","QueryValueEx","EnumValue"):
        monkeypatch.setattr(winreg,name,denied)


@pytest.fixture
def normal(qapp,tmp_path):
    items,releases=[],[]
    def make(*,mode="http-offline",backend_factory=None,hook=None,runtime=None,path=None,create=True):
        path=tmp_path/("normal-"+str(len(items))) if path is None else path
        target=NormalTarget.prepare(path,create=create)
        catalog=Catalog(target.root/"characters")
        storage=normal_storage(target,catalog.characters,hook=hook)
        c=NormalController(target,mode=mode,catalog=catalog,storage=storage,
            backend_factory=backend_factory,runtime=runtime,close_timeout=.03)
        items.append(c)
        wait(qapp,lambda:c.state in ("idle","failed"))
        from normal_test_setup import ensure_mains
        ensure_mains(qapp, c)
        return c
    make.releases=releases
    yield make
    for action in releases:
        action()
    for c in items:
        for job in c._jobs.values():
            if job.worker is not None:
                job.worker.stop()
                job.worker.retry_cleanup()
        if c.can_discard:
            c.discard()
            wait(qapp,lambda:c.active is None or c.active.terminal_saved,timeout=5)
        if c.state!="closed":
            c.begin_close()
            wait(qapp,lambda:c.state=="closed",timeout=5)
        c.deleteLater()
    QCoreApplication.sendPostedEvents(None,QEvent.DeferredDelete)


def settle(qapp,c):
    wait(qapp,lambda:c.state=="idle" and c.active is None and c._pending is None,timeout=8)


def rows(c):
    db=c.storage.target.database
    connection=sqlite3.connect(db.as_uri()+"?mode=ro&immutable=1",uri=True)
    try:
        return connection.execute("SELECT status,user_text,assistant_text FROM turns ORDER BY accepted_at_us").fetchall()
    finally:
        connection.close()


def test_multi_turn_context_char_edit_switch_settings_and_restart(qapp,normal):
    requests=[]
    def backend(request,control):
        requests.append(request)
        return synthetic_backend(request,control)
    c=normal(backend_factory=backend)
    profile=c.catalog.get(c.snapshot.conversations[0].character_id)
    assert c.save_character(replace(profile,relationship="合成の親しい友人",detailed_prompt="長い指示\n日本語🙂\n"))
    assert c.apply_preferences(replace(c.preferences,max_session_requests=8,
        llm=replace(c.llm_settings,max_output_tokens=64)))
    for i in range(3):
        assert c.send("合成入力"+str(i))
        settle(qapp,c)
    assert [len(r.history) for r in requests]==[0,1,2]
    assert "合成の親しい友人" in requests[0].persona and "日本語🙂" in requests[0].persona
    assert all(r.llm_settings.max_output_tokens==64 for r in requests)
    first=c.snapshot.selected
    other=next(x.id for x in c.snapshot.conversations if x.id!=first)
    assert c.switch(other)
    settle(qapp,c)
    assert c.send("別キャラの合成入力")
    settle(qapp,c)
    assert len(requests[-1].history)==0 and len(rows(c))==4
    summary=c.usage_ledger.summary()
    assert summary["reported_usage_count"]==4 and summary["unknown_cost_count"]==0
    assert all(r["source"]=="synthetic" for r in c.usage_ledger.records)
    assert summary["provider_known_estimated_usd"]=="0"
    root=c.storage.target.root
    c.begin_close()
    wait(qapp,lambda:c.state=="closed")
    restarted=normal(path=root,create=False)
    assert restarted.preferences.max_session_requests==8 and restarted.llm_settings.max_output_tokens==64
    assert len(restarted.snapshot.conversations)==2
    assert restarted.switch(first)
    settle(qapp,restarted)
    assert len(restarted.snapshot.history)==3
    assert restarted.usage_ledger.summary()["reported_usage_count"]==4


def test_closed_api_preserves_input_before_initial_save(qapp,normal):
    c=normal(mode="openai")
    assert c.enable_api() is False and not c.api_enabled
    assert c.send("合成入力") is False and c.active is None
    assert rows(c)==[] and c.session_requests_used==0 and not c.usage_ledger.records
    assert "CLOSED" in c.notice


def test_session_limit_counts_nonrefundable_requests_and_fake_stays_usable(qapp,normal):
    c=normal()
    assert c.apply_preferences(replace(c.preferences,max_session_requests=2))
    for i in range(2):
        assert c.send("回数制限の合成入力")
        settle(qapp,c)
    assert not c.can_send and not c.send("3件目")
    assert c.session_requests_used==2 and len(rows(c))==2
    assert c.set_mode("fake") and c.can_send
    assert c.send("Fakeは無料")
    settle(qapp,c)
    assert len(rows(c))==3 and c.session_requests_used==2


def test_initial_save_failure_does_not_allocate_generation_or_usage(qapp,normal):
    def hook(stage,command,connection):
        if stage=="before_begin":
            raise OSError("synthetic-write-failure")
    c=normal(hook=hook)
    assert c.send("未受付")
    settle(qapp,c)
    assert rows(c)==[] and c.session_requests_used==0 and not c.usage_ledger.records


def test_unsaved_final_retry_does_not_repeat_http(qapp,normal):
    fault=[True]
    def hook(stage,command,connection):
        from app.s1.model import TerminalWrite
        if stage=="before_commit" and isinstance(command,TerminalWrite) and fault[0]:
            raise OSError("synthetic-save-fault")
    normal.releases.append(lambda:fault.__setitem__(0,False))
    c=normal(hook=hook)
    assert c.send("保存失敗の合成入力")
    wait(qapp,lambda:c.state=="unsaved",timeout=5)
    retained=c.unsaved_text
    assert retained and not c.send("次の入力")
    assert not c.switch(next(x.id for x in c.snapshot.conversations if x.id!=c.snapshot.selected))
    fault[0]=False
    assert c.retry()
    settle(qapp,c)
    assert rows(c)[0][2]==retained and c.session_requests_used==1
    assert c.usage_ledger.summary()["reported_usage_count"]==1


@pytest.mark.parametrize("name",["A"*76,"B"*80,"C"*1000,"\x00\n\t\x85\u2028\u2029","長い\r\n日本語🙂"],ids=["boundary76","long80","long1000","control","unicode"])
def test_new_character_title_is_schema_safe_and_profile_remains_exact(qapp,normal,name):
    c=normal(mode="fake")
    profile=replace(c.catalog.profiles[0],character_id="normal-new",display_name=name)
    assert c.save_character(profile)
    wait(qapp,lambda:c.state=="idle" and c.selected_character_id=="normal-new" and not c.conversation_busy,timeout=5)
    assert c.selected_conversation is None
    assert c.create_main()
    wait(qapp,lambda:c.state=="idle" and not c.conversation_busy,timeout=5)
    assert c.catalog.get("normal-new").display_name==name
    if "\x00" in name:
        # Memory lookup precedes request validation, but does not accept a turn.
        assert c.send("合成") and c.memory_preparing and c.active is None
        wait(qapp, lambda: not c.memory_busy and c.state == "idle")
        assert c.active is None and rows(c) == [] and "未受付" in c.message
    healthy=next(x.id for x in c.snapshot.conversations if x.character_id=="s1-akari")
    assert c.switch(healthy)
    settle(qapp,c)
    assert c.can_send and c.send("合成")
    settle(qapp,c)
    assert _valid_title(conversation_title(name))
    root=c.storage.target.root
    c.begin_close()
    wait(qapp,lambda:c.state=="closed")
    reopened=normal(path=root,create=False,mode="fake")
    assert reopened.can_send and reopened.catalog.get("normal-new").display_name==name
    assert len(reopened.snapshot.conversations)==3


@pytest.mark.parametrize("stage",["conversation_before_commit","conversation_after_commit"])
def test_new_conversation_commit_ambiguity_does_not_duplicate(qapp,normal,stage):
    fault=[False]
    def hook(current,command,connection):
        if fault[0] and current==stage:
            raise OSError("synthetic-conversation-fault")
    c=normal(mode="fake",hook=hook)
    initial_count=len(c.snapshot.conversations)
    fault[0]=True
    assert c.create_sub("合成の障害試験")
    wait(qapp,lambda:not c.conversation_busy,timeout=5)
    assert c.state=="idle"
    assert len(c.snapshot.conversations)==initial_count+(stage=="conversation_after_commit")
    fault[0]=False
    root=c.storage.target.root
    c.begin_close()
    wait(qapp,lambda:c.state=="closed")
    reopened=normal(path=root,create=False,mode="fake")
    assert len(reopened.snapshot.conversations)==initial_count+(stage=="conversation_after_commit")
    assert reopened.can_send


def test_credential_close_failure_remains_owned_until_retry(qapp,normal):
    fault=[True]
    calls=[]
    class Registry(_SyntheticRegistry):
        @staticmethod
        def QueryValueEx(handle,name):
            calls.append("read")
            return "synthetic-private-key",1
        @staticmethod
        def CloseKey(handle):
            calls.append("close")
            if fault[0]:
                raise OSError("synthetic-secret-close-fault")
    normal.releases.append(lambda:fault.__setitem__(0,False))
    runtime=Runtime(guard=lambda:None,registry_factory=Registry,
        backend_factory=lambda r,c:synthetic_backend(r,c))
    c=normal(mode="openai",runtime=runtime)
    assert c.enable_api() and c.send("合成")
    wait(qapp,lambda:c.can_retry_cleanup,timeout=5)
    assert calls==["read","close"] and c.active.worker.physically_finished is False
    assert c.native_construction_unconfirmed is False
    fault[0]=False
    assert c.retry()
    settle(qapp,c)
    assert calls==["read","close","close"] and c.session_requests_used==1
    assert rows(c)[0][0]=="FAILED"
    assert c.usage_ledger.summary()["unknown_cost_count"]==1


def test_optional_usage_write_failure_keeps_canonical_reply(qapp,normal,monkeypatch):
    c=normal()
    def fail(generation,*,initial):
        c.usage_ledger._warn("usage_receipt_unconfirmed")
    monkeypatch.setattr(c.usage_ledger,"_publish",fail)
    assert c.send("usage保存の合成fault")
    settle(qapp,c)
    assert rows(c)[0][0]=="SUCCEEDED" and rows(c)[0][2]
    assert c.usage_ledger.summary()["reported_usage_count"]==1
    assert c.usage_ledger.summary()["persistence_warning"] is True




def test_closed_controller_qt_destruction_stays_on_gui_thread(qapp,tmp_path):
    import gc
    from threading import Thread,get_ident
    import weakref
    c=NormalController(NormalTarget.prepare(tmp_path/"qt-owner",create=True))
    wait(qapp,lambda:c.state=="idle")
    assert c.parent() is qapp
    c.begin_close()
    wait(qapp,lambda:c.state=="closed")
    owner=get_ident()
    destroyed=[]
    c.destroyed.connect(lambda *_:destroyed.append(get_ident()),Qt.DirectConnection)
    reference=weakref.ref(c)
    del c
    worker=Thread(target=gc.collect)
    worker.start()
    worker.join()
    assert reference() is not None and destroyed==[]
    reference().deleteLater()
    QCoreApplication.sendPostedEvents(None,QEvent.DeferredDelete)
    assert destroyed==[owner]
