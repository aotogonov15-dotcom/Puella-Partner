"""Drive the actual normal GUI in a fresh process; all provider I/O is synthetic."""
import argparse
import builtins
import contextlib
import hashlib
import importlib.abc
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
from time import monotonic
from traceback import extract_tb

parser=argparse.ArgumentParser()
parser.add_argument("scenario")
parser.add_argument("data_dir")
args=parser.parse_args()
VOICE_STARTUP_REFUSALS = {f"restart-daily-voice-{case}": case
                          for case in ("absent", "unbound", "other-id", "other-root", "case-alias", "runtime-overlap")}
daily_runtime = args.scenario in ("daily-runtime", "restart-daily-runtime")
daily_voice = daily_runtime or args.scenario in ("daily-voice", "restart-daily-voice", *VOICE_STARTUP_REFUSALS)
registered_voice=daily_voice or args.scenario in ("registered-voice", "restart-registered-voice")
repo=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(repo))
target=Path(args.data_dir)
state=dict(environment_lookups=0,network_attempts=0,credential_file_reads=0,
           registry_attempts=0,forbidden_imports=0)

class DenyUnsafeImports(importlib.abc.MetaPathFinder):
    def find_spec(self,fullname,path=None,target=None):
        if fullname=="winreg":
            state["registry_attempts"]+=1
            raise AssertionError("real_registry_import")
        # The registered WAV read lease uses only these existing Win32 path helpers.
        if registered_voice and fullname in ("app.smoke", "app.smoke.paths", "app.services.emergency_files"):
            return None
        denied=("openai","torch","irodori_tts","silentcipher","transformers","huggingface_hub",
            "app.smoke","app.main","app.main_window","app.product_composition",
            "app.services.conversation_store","app.services.product_persistence",
            "app.services.openai_chat_service","app.services.tts_service",
            "app.services.emergency_files","app.services.recovery")
        if any(fullname==name or fullname.startswith(name+".") for name in denied):
            state["forbidden_imports"]+=1
            raise AssertionError("legacy_or_sdk_dependency")
sys.meta_path.insert(0,DenyUnsafeImports())

def audit(event,arguments):
    # The installed-runtime probe uses ACL APIs from the same library as WinReg.
    acl_library = event == "ctypes.dlopen" and arguments and "advapi32" in str(arguments[0]).lower()
    registry_symbol = (event in ("ctypes.dlsym", "ctypes.dlsym/handle") and len(arguments) > 1
                       and str(arguments[1]).startswith("Reg"))
    if event.startswith("winreg.") or registry_symbol or (acl_library and not daily_runtime):
        state["registry_attempts"]+=1
        raise AssertionError("real_registry_access")
sys.addaudithook(audit)
original_get,original_item=os._Environ.get,os._Environ.__getitem__
forbidden_env={"HTTP_PROXY","HTTPS_PROXY","ALL_PROXY","NO_PROXY","SSL_CERT_FILE","SSL_CERT_DIR","SSLKEYLOGFILE"}
def check_env(key):
    if key.upper().startswith("OPENAI_") or key.upper() in forbidden_env:
        state["environment_lookups"]+=1
        raise AssertionError("credential_or_transport_environment")
def guarded_get(self,key,default=None):
    check_env(key)
    return original_get(self,key,default)
def guarded_item(self,key):
    check_env(key)
    return original_item(self,key)
os._Environ.get,os._Environ.__getitem__=guarded_get,guarded_item

def no_network(*args,**kwargs):
    state["network_attempts"]+=1
    raise AssertionError("real_network")
socket.create_connection=socket.getaddrinfo=socket.gethostbyname=no_network
socket.gethostbyname_ex=socket.gethostbyaddr=socket.getnameinfo=no_network
socket.socket.connect=socket.socket.connect_ex=socket.socket.sendto=no_network

def guarded_open(original):
    def opening(file,*args,**kwargs):
        if isinstance(file,(str,bytes,os.PathLike)):
            name=os.path.basename(os.fsdecode(file)).lower()
            if name.startswith(".env") or name in ("auth.json","credentials.json"):
                state["credential_file_reads"]+=1
                raise AssertionError("credential_file")
        return original(file,*args,**kwargs)
    return opening
builtins.open,io.open,os.open=guarded_open(builtins.open),guarded_open(io.open),guarded_open(os.open)

def hashes():
    return {p.relative_to(target).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
            for p in target.rglob("*") if p.is_file()} if target.exists() else {}

RELATIONSHIP="合成の接続試験の友人"
MESSAGES=("合成会話1です。","合成会話2です。","合成会話3です。","別の合成キャラクターへ質問します。")
RESTART_MESSAGE="再起動後の合成会話です。"
LONG_MESSAGE="停止確認用の合成文です。"*80
DRIVEN={"normal-fake","normal-http","restart-fake","restart-http","stop","switch-stop","resume"}

def make_driver():
    from PySide6 import QtCore,QtWidgets
    from app.normal.controller import DIALOGUE_FORMAT_GUIDANCE
    RealApplication=QtWidgets.QApplication
    class DrivenApplication(RealApplication):
        instance_for_probe=None
        def __init__(self,*positional,**keywords):
            super().__init__(*positional,**keywords)
            type(self).instance_for_probe=self
            self.probe_window=None
            self.probe_error=None
            self.probe_phase="startup"
            self.probe_started=monotonic()
            self.probe_first=None
            self.probe_other=None
            self.probe_sent=0
            self.probe_histories=[]
            self.probe_persona_matches=[]
            self.probe_cancelled=False
            self.probe_pending_send=None
            self.probe_timer=QtCore.QTimer(self)
            self.probe_timer.setInterval(5)
            self.probe_timer.timeout.connect(self.drive)
            self.probe_timer.start()
        def fail(self,code):
            self.probe_error=code
            self.probe_timer.stop()
            if self.probe_window is not None:
                self.probe_window.controller.begin_close()
            else:
                self.quit()
        def select(self,conversation):
            window=self.probe_window
            item=next(v for v in window.controller.snapshot.conversations if v.id==conversation)
            if item.character_id!=window.controller.selected_character_id:
                window.character_box.setCurrentIndex(window.character_box.findData(item.character_id))
                return
            index=window.conversation_box.findData(conversation)
            assert index>=0
            window.conversation_box.setCurrentIndex(index)
        def send(self,text,history_count):
            window=self.probe_window
            controller=window.controller
            assert controller.idle_boundary() and controller.can_send
            assert window.send_button.isEnabled()
            window.editor.setPlainText(text)
            window.send_button.click()
            if controller.active is None:
                assert controller.memory_preparing and controller.state=="memory_loading"
                self.probe_pending_send=(text,history_count)
                return
            self.observe_send(text,history_count)
        def observe_send(self,text,history_count):
            controller=self.probe_window.controller
            active=controller.active
            assert active is not None and active.request.user==text
            self.probe_histories.append(len(active.request.history))
            assert len(active.request.history)==history_count
            expected=controller.catalog.get(active.request.character_id).build_instructions()
            self.probe_persona_matches.append(active.request.persona==expected+DIALOGUE_FORMAT_GUIDANCE)
            assert self.probe_persona_matches[-1]
            if controller.snapshot.selected==self.probe_first:
                assert RELATIONSHIP in active.request.persona
            self.probe_sent+=1
        def drive(self):
            if self.probe_error:
                return
            if monotonic()-self.probe_started>12:
                self.fail("gui_driver_timeout")
                return
            try:
                from app.normal.window import NormalWindow
                if self.probe_window is None:
                    windows=[w for w in self.topLevelWidgets() if isinstance(w,NormalWindow)]
                    if not windows:
                        return
                    self.probe_window=windows[0]
                w=self.probe_window
                c=w.controller
                if self.probe_pending_send is not None:
                    if c.active is None:
                        assert c.memory_preparing
                        return
                    self.observe_send(*self.probe_pending_send)
                    self.probe_pending_send=None
                if c.state in ("failed","pending","unsaved","cleanup_unconfirmed","closing_unconfirmed"):
                    self.fail("unexpected_controller_state")
                    return
                if self.probe_phase=="startup":
                    if not c.idle_boundary():
                        return
                    assert w.registered_audio_button is None
                    profiles=c.catalog.profiles
                    assert len(profiles)>=2
                    missing=next((p.character_id for p in profiles if not any(
                        v.character_id==p.character_id and v.role=="MAIN" for v in c.snapshot.conversations)),None)
                    if missing is not None:
                        if c.selected_character_id!=missing:
                            w.character_box.setCurrentIndex(w.character_box.findData(missing))
                        else:
                            w.main_button.click()
                        return
                    first_id=profiles[0].character_id
                    other_id=profiles[1].character_id
                    self.probe_first=next(item.id for item in c.snapshot.conversations if item.character_id==first_id)
                    self.probe_other=next(item.id for item in c.snapshot.conversations if item.character_id==other_id)
                    if args.scenario.startswith("restart"):
                        assert c.snapshot.selected==self.probe_other
                        assert len(c.snapshot.turns)==1
                        assert c.preferences.llm.max_output_tokens==64
                        assert c.catalog.get(first_id).relationship==RELATIONSHIP
                        self.select(self.probe_first)
                        self.probe_phase="restart_selected"
                        return
                    if c.snapshot.selected!=self.probe_first:
                        self.select(self.probe_first)
                        return
                    w.model_edit.setText("gpt-4.1-mini")
                    w.tokens_spin.setValue(64)
                    w.input_bytes_spin.setValue(8192)
                    w.apply_settings_button.click()
                    assert c.preferences.llm.max_output_tokens==64
                    w.character_relationship.setPlainText(RELATIONSHIP)
                    w.save_character_button.click()
                    assert c.catalog.get(first_id).relationship==RELATIONSHIP
                    self.probe_phase="first_three"
                if self.probe_phase=="restart_selected":
                    if not c.idle_boundary() or c.snapshot.selected!=self.probe_first:
                        return
                    assert len(c.snapshot.turns)==3
                    assert all(turn.user in w.history.toPlainText() for turn in c.snapshot.turns)
                    self.send(RESTART_MESSAGE,3)
                    self.probe_phase="restart_done"
                    return
                if self.probe_phase=="restart_done":
                    if c.idle_boundary():
                        assert len(c.snapshot.turns)==4 and c.snapshot.turns[-1].status=="SUCCEEDED"
                        self.probe_phase="closing"
                        w.close()
                    return
                if self.probe_phase=="first_three":
                    if not c.idle_boundary():
                        return
                    if args.scenario in ("stop","switch-stop","resume"):
                        if self.probe_sent==0:
                            self.send(MESSAGES[0],0)
                        elif self.probe_sent==1:
                            assert c.snapshot.turns[-1].status=="SUCCEEDED"
                            self.send(LONG_MESSAGE,1)
                            self.probe_phase="await_partial"
                        return
                    if self.probe_sent<3:
                        self.send(MESSAGES[self.probe_sent],self.probe_sent)
                        return
                    assert len(c.snapshot.turns)==3 and all(t.status=="SUCCEEDED" for t in c.snapshot.turns)
                    self.select(self.probe_other)
                    self.probe_phase="other_selected"
                    return
                if self.probe_phase=="other_selected":
                    if not c.idle_boundary() or c.snapshot.selected!=self.probe_other:
                        return
                    assert not c.snapshot.history and not c.snapshot.turns
                    self.send(MESSAGES[3],0)
                    self.probe_phase="four_done"
                    return
                if self.probe_phase=="four_done":
                    if c.idle_boundary():
                        assert len(c.snapshot.turns)==1 and c.snapshot.turns[-1].status=="SUCCEEDED"
                        self.probe_phase="closing"
                        w.close()
                    return
                if self.probe_phase=="await_partial":
                    if not c.partial:
                        return
                    if args.scenario=="stop":
                        w.stop_button.click()
                    elif args.scenario=="resume":
                        c.interrupt_resume()
                    else:
                        self.select(self.probe_other)
                    self.probe_cancelled=True
                    self.probe_phase="await_cancel"
                    return
                if self.probe_phase=="await_cancel":
                    if not c.idle_boundary():
                        return
                    if args.scenario=="switch-stop":
                        assert c.snapshot.selected==self.probe_other and not c.snapshot.turns
                        self.send(MESSAGES[3],0)
                        self.probe_phase="four_done"
                    else:
                        assert len(c.snapshot.turns)==2 and c.snapshot.turns[-1].status=="CANCELLED"
                        self.probe_phase="closing"
                        w.close()
            except BaseException:
                self.fail("gui_driver_assertion")
    QtWidgets.QApplication=DrivenApplication
    return DrivenApplication


def run():
    from app.normal.__main__ import main
    if daily_voice:
        from s50_daily_voice_probe import run_daily_voice

        proof = run_daily_voice(main, target, restart=args.scenario.startswith("restart"),
                                voice_case=VOICE_STARTUP_REFUSALS.get(args.scenario, "matched"),
                                installed_runtime=daily_runtime)
        assert not any(state.values())
        return {**proof, **state, "pass": True}
    if registered_voice:
        from s47_registered_voice_probe import run_registered_voice

        proof = run_registered_voice(main, target, restart=args.scenario.startswith("restart"))
        assert not any(state.values())
        return {**proof, **state, "pass": True}
    driven=args.scenario in DRIVEN
    mode="fake" if args.scenario in ("normal-fake","restart-fake") else "http-offline"
    cases={
        "live":["--data-dir",str(target),"--create","--mode","openai"],
        "live-existing":["--data-dir",str(target),"--mode","openai"],
        "invalid-key":["--data-dir",str(target),"--api-key","synthetic-private-invalid-key"],
        "invalid-mode":["--data-dir",str(target),"--mode","synthetic-private-invalid-mode"],
        "invalid-limit":["--data-dir",str(target),"--max-posts","3"],
        "missing-data-dir":[],
        "existing-create":["--data-dir",str(target),"--create"],
        "unknown-store":["--data-dir",str(target)],
    }
    if driven:
        cases[args.scenario]=["--data-dir",str(target),"--mode",mode]
        if not args.scenario.startswith("restart"):
            cases[args.scenario].append("--create")
    assert args.scenario in cases
    before=hashes()
    application=make_driver() if driven else None
    output,errors=io.StringIO(),io.StringIO()
    with contextlib.redirect_stdout(output),contextlib.redirect_stderr(errors):
        try:
            code=main(cases[args.scenario])
        except SystemExit as error:
            code=error.code
    combined=output.getvalue()+errors.getvalue()
    assert not any(secret in combined for secret in
        ("synthetic-private","synthetic-environment-secret","synthetic-normal-private-token"))
    result={"scenario":args.scenario,"exit_code":code}
    if driven:
        app=application.instance_for_probe
        assert app is not None and app.probe_error is None
        controller=app.probe_window.controller
        assert code==0 and controller.state=="closed" and controller.storage.physically_closed
        assert not controller._jobs and controller.usage_ledger.summary()["pending_count"]==0
        assert all(app.probe_persona_matches)
        assert not controller.api_enabled
        db=target/"conversations/conversations.sqlite3"
        connection=sqlite3.connect(db.resolve().as_uri()+"?mode=ro&immutable=1",uri=True)
        try:
            assert connection.execute("PRAGMA quick_check").fetchone()==("ok",)
            rows=connection.execute("SELECT status,user_text,assistant_text FROM turns ORDER BY accepted_at_us").fetchall()
        finally:
            connection.close()
        statuses=[row[0] for row in rows]
        if args.scenario in ("normal-fake","normal-http"):
            assert statuses==["SUCCEEDED"]*4 and app.probe_histories==[0,1,2,0]
        elif args.scenario.startswith("restart"):
            assert statuses==["SUCCEEDED"]*5 and app.probe_histories==[3]
        else:
            expected=["SUCCEEDED","CANCELLED"]+(["SUCCEEDED"] if args.scenario=="switch-stop" else [])
            assert statuses==expected and rows[1][2] is None and app.probe_cancelled
        result.update(normal_exit=True,turn_count=len(rows),statuses=statuses,
                      request_history_counts=app.probe_histories,persona_matches=True,
                      observed_requests=app.probe_sent,synthetic_cancel=app.probe_cancelled)
        if mode=="http-offline":
            usage=controller.usage_ledger.records
            assert len(usage)==len(rows) and all(r["source"]=="synthetic" for r in usage)
            assert controller.usage_ledger.summary()["provider_known_estimated_usd"]=="0"
            result["usage_records"]=len(usage)
        for file in target.rglob("*"):
            if file.is_file():
                raw=file.read_bytes()
                assert b"synthetic-environment-secret" not in raw and b"synthetic-normal-private-token" not in raw
    else:
        assert code==2 and errors.getvalue() and not output.getvalue()
        assert hashes()==before
        if args.scenario.startswith("live"):
            assert "CLOSED" in errors.getvalue()
        result["preserved_existing_data"]=True
    assert not any(state.values())
    return {**result,**state,"pass":True}

try:
    proof=run()
except BaseException as error:
    locations=[f"{Path(frame.filename).name}:{frame.lineno}" for frame in extract_tb(error.__traceback__)]
    print(json.dumps({"scenario":args.scenario,"failure_type":type(error).__name__,"locations":locations}))
    raise SystemExit(3)
print(json.dumps(proof))
