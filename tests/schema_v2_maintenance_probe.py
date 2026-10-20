"""Separate PID R5 observation, only pre-authorized synthetic fixture requests."""
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from PySide6.QtCore import QCoreApplication
from app.services.conversation_store import ConversationStore
from app.services.schema_maintenance import MaintenanceRequest


if __name__=="__main__":
    app=QCoreApplication([])
    request=MaintenanceRequest(**json.loads(Path(sys.argv[1]).read_bytes()))
    calls=[]
    def hook(event):
        if event=="maintenance_before_sql": calls.append(event)
        if len(sys.argv)>2 and event==sys.argv[2]: raise OSError("synthetic return loss")
    store=ConversationStore(app_root=Path(request.database).parents[1],_test_hook=hook)
    result=(store.start() if len(sys.argv)>2 and sys.argv[2]=="normal" else store.start_maintenance(request)).result(10)
    store.close()
    facts=dict(pid=os.getpid(),ready=result.ready,closed=store.observe().physically_closed,sql_attempts=len(calls))
    assert not store._thread._maintenance_connections
    store.dispose_qt_resources()
    print(json.dumps(facts),flush=True)
