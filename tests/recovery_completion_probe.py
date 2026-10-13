"""Isolated synthetic recovery contenders. No real provider or API."""
import json
import os
from pathlib import Path
import sys
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
os.environ["QT_QPA_PLATFORM"] = "offscreen"
from app.models.recovery import RecoveryAction
from app.services.conversation_store import ConversationStore
from app.services.emergency_files import EmergencyFiles
from app.services.recovery_workflow import operate
from app.services.turn_persistence import TurnPersistenceOwner


def main():
    mode, directory, barrier = sys.argv[1:]
    root = Path(directory)
    deadline = monotonic() + 15
    while not Path(barrier).exists():
        assert monotonic() < deadline
        sleep(.01)
    if mode in ("publish", "publish-after-admission"):
        files = EmergencyFiles(root / "PuellaPartnerEmergency")
        source = json.loads((root / "synthetic-input.json").read_text(encoding="utf-8"))
        files.writer_version = 2
        if mode == "publish-after-admission":
            (root / "publication-attempted").touch()
        path = files.publish(source["session"], source["revision"], source["entries"])
        if mode == "publish-after-admission":
            assert (root / "admission-accepted").exists(), "publication overtook formal Input acceptance"
        print(json.dumps(dict(published=path.name)), flush=True)
        return
    while True:
        store = ConversationStore(app_root=root / "PuellaPartner")
        result = store.start(recovery=True).result(10)
        if store.phase.value in ("READY", "RECOVERY"): break
        store.close()
        assert monotonic() < deadline, result.failure.value
        sleep(.03)
    core = TurnPersistenceOwner(store)
    files = EmergencyFiles(store.emergency_location)
    backup = SimpleNamespace(_files_root=files.root, product=SimpleNamespace(core=core), session=uuid4().hex)
    snapshots, issues = files.scan(uuid4().hex)
    assert not issues
    refs = [(str(p), e) for p, v in snapshots for e in v["entries"]]
    if mode == "prune":
        from app.services.emergency_disposition import prune
        progress = []
        def confirm(path, entry, state):
            outcomes = operate(backup, [(str(path), entry)], RecoveryAction.CHECK)
            progress.extend(outcomes)
            return bool(outcomes and outcomes[0][2] and outcomes[0][3] in ("RESTORED", "DB_ALREADY_SAVED", "ABANDONED"))
        removed = prune(files, current_session=uuid4().hex, confirm=confirm, now_us=2**62)
        for record, _, confirmed, _ in progress: assert core.finish_recovery(record, disposition_confirmed=confirmed)
        codes = ["PRUNED" if removed else "RETAINED"]
    else:
        outcomes = operate(backup, refs, RecoveryAction(mode))
        codes = [result.code for _, result, _, _ in outcomes]
        for record, _, confirmed, _ in outcomes: assert core.finish_recovery(record, disposition_confirmed=confirmed)
    store.close()
    store.dispose_qt_resources()
    print(json.dumps(dict(codes=codes, closed=store.observe().physically_closed)), flush=True)


if __name__ == "__main__": main()
