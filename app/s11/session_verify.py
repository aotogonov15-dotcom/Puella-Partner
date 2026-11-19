"""S28の保存・再開・正常終端を正式PASSの公開前に照合する。"""
from contextlib import closing
from datetime import date
from hashlib import file_digest, sha256
from math import isfinite
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
from time import monotonic
from uuid import uuid4

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).absolute().parents[2]))

from app.normal.irodori_launch import canonical
from app.normal.tts_worker import TtsWorkerError
from app.s11.evidence import publish_record, record_bytes
from app.s11.finalization import _OLD_PHASES, _PHASES, verify_finalization
from app.s11.gate import decode, read_bounded, safe_path
from app.s11.session_gate import STOP_DELAY_SECONDS, TERMINALS, TURNS
RESULT_SCHEMA = "puella-s28-gui-result-v1"
CLOSURE_SCHEMA = "puella-s28-gui-closure-v1"
CODE = "s28_acceptance_evidence_unconfirmed"


def _require(condition):
    if not condition:
        raise TtsWorkerError(CODE)


def _hash(value):
    return sha256(canonical(value)).hexdigest()


def _hex(value, length):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{%d}" % length, value) is not None


def _record(path):
    raw = read_bounded(path)
    data = decode(raw)
    _require(type(data) is dict and record_bytes(data) == raw)
    return data


def _when(value):
    return type(value) in (int, float) and isfinite(value) and value >= 0


def _positive_int(value):
    return type(value) is int and value > 0


def _db_state(root, character_id):
    """既存ownerの帰還後だけ、使い捨て合成ストアをread-onlyで観測する。"""
    chat = safe_path(Path(root) / "chat", exists=True)
    path = safe_path(chat / "conversations" / "conversations.sqlite3", exists=True)
    info = path.stat()
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    _require(not any(path.with_name(path.name + suffix).exists()
                     for suffix in ("-wal", "-shm", "-journal")))
    with path.open("rb") as stream:
        digest = file_digest(stream, "sha256").hexdigest()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        _require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
                 and not db.execute("PRAGMA foreign_key_check").fetchall())
        roles = db.execute(
            "SELECT conversation_id,character_id,state,role,main_id FROM conversations "
            "JOIN normal_conversation_roles USING(conversation_id,character_id)").fetchall()
        _require(len(roles) == 1)
        main = roles[0][0]
        _require(_hex(main, 32) and roles[0][1:] == (character_id, "LIVE", "MAIN", main))
        _require(db.execute("SELECT conversation_id,character_id FROM normal_conversation_navigation "
                            "WHERE selected=1").fetchall() == [(main, character_id)])
        rows = db.execute("SELECT conversation_id,turn_id,turn_seq,status,user_text,assistant_text "
                          "FROM turns ORDER BY turn_seq").fetchall()
        _require(len(rows) == 3 and len({row[1] for row in rows}) == 3)
        for index, (row, (user, speech)) in enumerate(zip(rows, TURNS), 1):
            _require(row[0] == main and _hex(row[1], 32)
                     and row[2:] == (index, "SUCCEEDED", user, "「" + speech + "」"))
    with path.open("rb") as stream:
        _require(file_digest(stream, "sha256").hexdigest() == digest)
    return dict(main_id=main, turns=[list(row[1:3]) for row in rows], db_sha256=digest)


def _closed_record(read, plan, live, deadline):
    names = ("started", "shutdown_ack", "return_wait", "returned")
    records = [read("native-close-" + name) for name in names]
    times = [record["observed_at"] for record in records]
    _require(all(_when(t) for t in times) and times == sorted(times) and times[-1] < deadline)
    shutdown_timeout = plan.launch.timeouts.shutdown
    _require(times[1] - times[0] <= shutdown_timeout and times[-1] - times[1] <= shutdown_timeout)
    for phase, record in zip(names, records):
        _require(record["phase"] == phase and record["plan"] == plan.fingerprint
                 and record["schema"] == "puella-s11-native-close-v1"
                 and record["failure"] is None and record["historical_close_failure"] is False
                 and record["backend_allocated"] is True)
    started, ack, waiting, returned = records
    _require(started["shutdown_attempted"] is False and started["returned"] is False
             and ack["shutdown_attempted"] is True
             and {key: value for key, value in ack.items() if key not in ("phase", "observed_at")}
                 == {key: value for key, value in waiting.items() if key not in ("phase", "observed_at")})
    _require(returned["shutdown_attempted"] is True and returned["returned"] is True
             and type(returned["exit_code"]) is int and returned["exit_code"] == 0
             and all(returned[key] is True for key in ("stdout_eof", "stderr_eof", "writer_complete")))
    if not live:
        _require(returned["native"] is None)
        return times[-1]
    all_native = returned["native"]
    _require(all(all_native[key] is True for key in ("direct_returned", "tree_returned",
                        "exception_evidence_known", "exact_return_available"))
             and type(all_native["exception_count"]) is int and all_native["exception_count"] == 0)
    exact = all_native["exact_return"]
    members = exact["members"]
    _require(type(members) is list and _positive_int(exact["job_total"])
             and exact["job_total"] == len(members)
             and all(type(exact[key]) is int and exact[key] == 0
                     for key in ("job_active", "direct_wait", "members_omitted")))
    identities = set()
    for row in members:
        _require(_positive_int(row["pid"]) and _positive_int(row["creation"])
                 and all(type(row[key]) is int and row[key] == 0 for key in ("wait", "exit_event")))
        identities.add((row["pid"], row["creation"]))
    _require(len({pid for pid, _ in identities}) == len(members)
             and _positive_int(exact["direct_pid"]) and exact["direct_pid"] in {pid for pid, _ in identities})
    gpu = read("cuda")
    _require(gpu["name"] == plan.gpu_record["name"] and gpu["bf16"] is True
             and type(gpu["cuda_ordinal"]) is int and gpu["cuda_ordinal"] == 0
             and _positive_int(gpu["major"]) and gpu["major"] >= 8
             and gpu["uuid"].lower().removeprefix("gpu-")
                 == plan.gpu_record["uuid"].lower().removeprefix("gpu-"))
    if plan.disable_debug_heap:
        heap = read("worker-debug-heap")
        _require(heap["schema"] == "puella-s27-worker-debug-heap-v1"
                 and heap["plan"] == plan.fingerprint and heap["debugger_present"] is True
                 and type(heap["nt_global_flags"]) is int and not heap["nt_global_flags"] & 0x70
                 and _positive_int(heap["worker_pid"]) and _positive_int(heap["worker_creation"])
                 and (heap["worker_pid"], heap["worker_creation"]) in identities)
    return times[-1]


def _verify_authority(plan, proof, deadline):
    from app.s11.session_gate import (ApprovedAudioSession, INVENTORY_SCHEMA,
                                      _read_inventory, check_approval_fields)

    _require(set(proof) == {"schema", "plan", "approval", "deadline", "nonce"}
             and proof["schema"] == plan.proof_schema and canonical(proof["plan"]) == plan.raw
             and proof["deadline"] == deadline and _when(proof["deadline"]) and _hex(proof["nonce"], 32))
    values = dict(proof["approval"])
    values["approved_on"] = date.fromisoformat(values["approved_on"])
    approval = ApprovedAudioSession(**values)
    check_approval_fields(plan, approval, today=approval.approved_on)
    inventory = _read_inventory(plan)
    _require(approval.record() == proof["approval"]
             and inventory["schema"] == INVENTORY_SCHEMA
             and inventory["execution_sha"] == approval.execution_sha)


def _run_evidence(plan, live):
    from app.s11.session_gate import AudioSessionPlan

    _require(type(plan) is AudioSessionPlan and type(live) is bool)
    root = Path(plan.root) / "evidence"
    receipts = {}

    def read(name):
        value = _record(root / (name + ".json"))
        receipts[name] = value
        return value

    prefixes = ("parent-generate", "child-generate", "saved", "playback")
    for prefix in prefixes:
        expected = set() if prefix == "child-generate" and not live else {
            f"{prefix}-{index}.json" for index in range(1, len(TURNS) + 1)}
        _require({path.name for path in root.glob(prefix + "*.json")} == expected)

    fingerprint = plan.fingerprint
    start = read("start")
    deadline = start["deadline"]
    _require(start == dict(plan=fingerprint, live=live, deadline=deadline)
             and start["live"] is live and _when(deadline))
    _require(read("worker") == dict(plan=fingerprint, consumed=True)
             and receipts["worker"]["consumed"] is True)
    if live:
        proof = read("authority")
        _verify_authority(plan, proof, deadline)
        _require(read("child-start") == dict(plan=fingerprint, nonce=proof["nonce"]))
        from types import SimpleNamespace
        verify_finalization(SimpleNamespace(plan=plan))
        for phase in _OLD_PHASES:
            read("child-close-" + phase)
        for phase in _PHASES:
            read("child-finalization-" + phase)
    _require(not (root / "native-close-abort_wait.json").exists())
    returned_at = _closed_record(read, plan, live, deadline)
    for event in ("preload", "shutdown"):
        expected = dict(plan=fingerprint, kind=event)
        _require(read("parent-" + event) == expected)
        if live:
            _require(read("child-" + event) == expected)
    claim = read("parent-claim_character")
    runtime = claim["runtime_generation"]
    _require(claim == dict(plan=fingerprint, kind="claim_character", character_session_id=plan.character_id,
                           id=claim["id"], runtime_generation=runtime)
             and type(runtime) is str and bool(runtime) and type(claim["id"]) is str and bool(claim["id"]))
    if live:
        _require(read("child-claim_character") == claim)

    saved = _db_state(plan.root, plan.character_id)
    stop = read("stop")
    armed = read("stop-armed") if plan.armed_stop else None
    wav_metadata, events, ids, paths, requests = [], [], set(), set(), set()
    previous = deadline - 600
    for index, (turn_id, seq) in enumerate(saved["turns"], 1):
        generated = read(f"parent-generate-{index}")
        path_token = generated["output_path_sha256"]
        request_id = generated["id"]
        _require(generated == dict(plan=fingerprint, kind="generate", index=index, id=request_id,
                                   frame_sha256=generated["frame_sha256"], runtime_generation=runtime,
                                   character_session_id=plan.character_id, output_path_sha256=path_token)
                 and type(generated["index"]) is int and type(request_id) is str and bool(request_id)
                 and request_id not in requests and _hex(generated["frame_sha256"], 64)
                 and _hex(path_token, 64) and path_token not in paths)
        if live:
            _require(read(f"child-generate-{index}") == generated)
        requests.add(request_id)
        paths.add(path_token)
        commit = read(f"saved-{index}")
        saved_at = commit["observed_at"]
        _require(commit == dict(plan=fingerprint, index=index, main_id=saved["main_id"],
                                turn_id=turn_id, seq=seq, observed_at=saved_at)
                 and type(commit["index"]) is int and type(commit["seq"]) is int
                 and _when(saved_at) and previous <= saved_at <= returned_at)
        audio = read(f"playback-{index}")
        playback_id = audio["playback_id"]
        sequence = [["admitted", ""], ["started", ""], ["terminal", TERMINALS[index - 1]], ["released", ""]]
        times = audio["event_times"]
        _require(audio == dict(plan=fingerprint, index=index, events=sequence, playback_id=playback_id,
                               wav_sha256=audio["wav_sha256"], file_bytes=audio["file_bytes"],
                               output_path_sha256=path_token, event_times=times)
                 and type(audio["index"]) is int and _hex(playback_id, 32) and playback_id not in ids
                 and _hex(audio["wav_sha256"], 64) and _positive_int(audio["file_bytes"]) and audio["file_bytes"] > 44)
        _require(type(times) is list and len(times) == 4 and all(_when(t) for t in times)
                 and times == sorted(times) and previous <= times[0] <= times[-1] <= returned_at)
        if index == 2:
            when = stop["observed_at"]
            expected_stop = dict(plan=fingerprint, index=2, playback_id=playback_id,
                                 turn_id=turn_id, observed_at=when)
            if armed is not None:
                armed_at = armed["observed_at"]
                due_at = max(saved_at, times[1]) + STOP_DELAY_SECONDS
                _require(armed == dict(plan=fingerprint, index=2, observed_at=armed_at)
                         and type(armed["index"]) is int and _when(armed_at)
                         and previous <= armed_at <= min(saved_at, times[0])
                         and _when(when) and due_at <= when)
                expected_stop["due_at"] = due_at
            _require(stop == expected_stop
                     and type(stop["index"]) is int and _when(when)
                     and max(saved_at, times[1]) <= when <= times[2])
        ids.add(playback_id)
        previous = max(saved_at, times[-1])
        wav_metadata.append(dict(file_bytes=audio["file_bytes"], sha256=audio["wav_sha256"]))
        events.extend(dict(kind=kind, playback_id=playback_id, outcome=outcome)
                      for kind, outcome in sequence)

    pending = read("reopen-request")
    child = read("reopen-child")
    reopened = read("reopen")
    _require(pending == dict(plan=fingerprint, live=live, deadline=deadline, character_id=plan.character_id,
                             before=saved, parent_pid=pending["parent_pid"], nonce=pending["nonce"],
                             parent_python=pending["parent_python"], interpreter=pending["interpreter"],
                             site_packages=pending["site_packages"])
             and (not live or pending["parent_python"] == plan.parent_python)
             and pending["live"] is live and _positive_int(pending["parent_pid"])
             and _hex(pending["nonce"], 32))
    request_sha = _hash(pending)
    _require(read("reopen-child-start") == dict(plan=fingerprint, request_sha256=request_sha,
                                               child_pid=child["child_pid"]))
    _verify_reopen_child(pending, child)
    _require(reopened == dict(plan=fingerprint, request_sha256=request_sha, child_pid=child["child_pid"],
                              exit_code=0, checked_at=reopened["checked_at"])
             and type(reopened["exit_code"]) is int and _when(reopened["checked_at"])
             and returned_at <= child["closed_at"] <= reopened["checked_at"] < deadline)
    output = safe_path(plan.launch.output_root, exists=True)
    _require(not list(output.rglob("*.wav")) and not any(root.glob("*.pending")))
    return _hash(receipts), events, wav_metadata


def verify_run_evidence(plan, *, live):
    """PASS候補の検証。原証拠を読み取り、結合用のSHA-256を返す。"""
    try:
        return _run_evidence(plan, live)[0]
    except (OSError, KeyError, TypeError, ValueError, RecursionError, sqlite3.Error, OverflowError, TtsWorkerError):
        raise TtsWorkerError(CODE) from None


def verify_audio_session(plan, result):
    """正式PASSと終了記録を原証拠から独立照合する。"""
    try:
        root = Path(plan.root) / "evidence"
        final = _record(root / "result.json")
        closure = _record(root / "closure.json")
        proof, events, wav = _run_evidence(plan, final["live"])
        _require(canonical(result) == canonical(dict(final, closure=closure))
                 and final["closure_sha256"] == sha256(record_bytes(closure)).hexdigest()
                 and type(final["close_wait_observed"]) is bool)
        common = dict(plan=plan.fingerprint, state="PASS", failure=None, deadline_exceeded=False,
                      counts=dict(start=1, worker=1, preload=1, claim_character=1,
                                  generate=3, playback=3, shutdown=1),
                      close_wait_observed=final["close_wait_observed"], main_count=1,
                      sink_receipts=3, playback_events=events, real_playback=3 if final["live"] else 0,
                      simulated_playback_started=0 if final["live"] else 3,
                      confirmed_evidence_sha256=proof)
        expected_final = dict(common, schema=RESULT_SCHEMA, live=final["live"], normal_exit=True,
                              owner_retained=False, synthetic_generation_count=3, accepted_turns=3,
                              wav_metadata=wav)
        expected_closure = dict(common, schema=CLOSURE_SCHEMA, evidence_failed=False,
                                controller_closed=True, storage_closed=True, audio_closed=True)
        _require(canonical({k: final[k] for k in expected_final}) == canonical(expected_final)
                 and canonical({k: closure[k] for k in expected_closure}) == canonical(expected_closure))
        return final, closure
    except (OSError, KeyError, TypeError, ValueError, RecursionError, sqlite3.Error, OverflowError, TtsWorkerError):
        raise TtsWorkerError(CODE) from None


def _verify_reopen_child(request, report):
    _require(report == dict(plan=request["plan"], request_sha256=_hash(request),
                            child_pid=report["child_pid"], main_id=request["before"]["main_id"],
                            turns=request["before"]["turns"], db_sha256=request["before"]["db_sha256"],
                            history_verified=True, worker_starts=0, closed_at=report["closed_at"])
             and report["history_verified"] is True and type(report["worker_starts"]) is int
             and _positive_int(report["child_pid"]) and report["child_pid"] != request["parent_pid"]
             and _when(report["closed_at"]) and report["closed_at"] < request["deadline"])


def reopen_session(plan, deadline, *, on_timeout=None, on_interruption=None):
    """閉鎖済みの合成ストアを、一度だけ別GUIプロセスで照合する。"""
    root = safe_path(plan.root, exists=True)
    evidence = root / "evidence"
    start = _record(evidence / "start.json")
    _require(start["plan"] == plan.fingerprint and type(start["live"]) is bool
             and start["deadline"] == deadline and _when(deadline) and monotonic() < deadline)
    live = start["live"]
    before = _db_state(root, plan.character_id)
    _require(not list(safe_path(plan.launch.output_root, exists=True).rglob("*.wav")))
    _closed_record(lambda name: _record(evidence / (name + ".json")), plan, live, deadline)
    import sysconfig

    # On Windows a venv launcher starts a second Python process. Launch its
    # actual CPython directly so this Popen handle owns the GUI/DB process.
    parent_python = safe_path(sys.executable, exists=True)
    interpreter = safe_path(sys._base_executable, exists=True)
    site_packages = safe_path(sysconfig.get_path("purelib"), exists=True)
    _require(not live or parent_python == Path(plan.parent_python))
    request = dict(plan=plan.fingerprint, live=live, deadline=deadline, character_id=plan.character_id,
                   before=before, parent_pid=os.getpid(), nonce=uuid4().hex,
                   parent_python=str(parent_python), interpreter=str(interpreter),
                   site_packages=str(site_packages))
    publish_record(evidence / "reopen-request.json", request)
    if monotonic() >= deadline:
        _notify(on_timeout, False)
        raise TtsWorkerError("s11_deadline")
    system = Path(plan.launch.system_root)
    environment = dict(SystemRoot=str(system), WINDIR=str(system), PATH=str(system / "System32"),
                       HOME=str(root / "runtime" / "home"), USERPROFILE=str(root / "runtime" / "home"),
                       LOCALAPPDATA=str(root / "runtime" / "local"), APPDATA=str(root / "runtime" / "roaming"),
                       TEMP=str(root / "runtime" / "tmp"), TMP=str(root / "runtime" / "tmp"))
    if not live:
        environment["QT_QPA_PLATFORM"] = "offscreen"
    command = [str(interpreter), "-I", "-S", "-B", str(Path(__file__).absolute()), "--reopen",
               str(root), _hash(request)]
    # Popen retains the exact process handle. Reaching the deadline never
    # equates to return and never calls kill/terminate on an open store owner.
    with subprocess.Popen(command, cwd=root, env=environment, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
        try:
            exit_code = _wait_reopen(process, deadline, on_timeout=on_timeout, on_interruption=on_interruption)
        finally:
            checked = monotonic()
            if process.returncode is not None:
                publish_record(evidence / "reopen.json", dict(plan=plan.fingerprint,
                    request_sha256=_hash(request), child_pid=process.pid,
                    exit_code=process.returncode, checked_at=checked))
        if checked >= deadline:
            _notify(on_timeout, False)
            raise TtsWorkerError("s11_deadline")
        _require(exit_code == 0)
        report = _record(evidence / "reopen-child.json")
        _verify_reopen_child(request, report)
        _require(report["child_pid"] == process.pid and _db_state(root, plan.character_id) == before)


def _notify(callback, owner_retained):
    if callback is not None:
        callback(owner_retained)


def _wait_reopen(process, deadline, *, on_timeout, on_interruption):
    try:
        return process.wait(timeout=max(0, deadline - monotonic()))
    except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
        timed_out = isinstance(error, subprocess.TimeoutExpired)
        try:
            _notify(on_timeout if timed_out else on_interruption, True)
        finally:
            while True:
                try:
                    process.wait()
                except KeyboardInterrupt:
                    continue
                break
        raise TtsWorkerError("s11_deadline" if timed_out else "s11_event_loop_interrupted") from None


def _reopen_child(root_dir, request_sha):
    root = safe_path(root_dir, exists=True)
    evidence = root / "evidence"
    request = _record(evidence / "reopen-request.json")
    start = _record(evidence / "start.json")
    _require(_hash(request) == request_sha and _hex(request["plan"], 64)
             and type(request["live"]) is bool and start == {
                 "plan": request["plan"], "live": request["live"], "deadline": request["deadline"]}
             and _positive_int(request["parent_pid"]) and request["parent_pid"] == os.getppid()
             and request["parent_pid"] != os.getpid()
             and _when(request["deadline"]) and 0 < request["deadline"] - monotonic() <= 600)
    from app.s11.gate import CHARACTER

    _require(request["character_id"] == CHARACTER
             and _db_state(root, CHARACTER) == request["before"])
    _require(safe_path(sys.executable, exists=True) == Path(request["interpreter"]))
    site_packages = safe_path(request["site_packages"], exists=True)
    _require(site_packages == Path(request["parent_python"]).parents[1] / "Lib" / "site-packages")
    sys.path.append(str(site_packages))
    publish_record(evidence / "reopen-child-start.json",
                   dict(plan=request["plan"], request_sha256=request_sha, child_pid=os.getpid()))

    from types import SimpleNamespace
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication

    from app.normal.audio import AudioPipeline
    from app.normal.controller import NormalController
    from app.normal.runtime import Runtime
    from app.normal.storage import NormalTarget
    from app.normal.window import NormalWindow
    from app.s11.operator import SyntheticCatalog

    worker_starts = 0

    def deny(*_args, **_kwargs):
        nonlocal worker_starts
        worker_starts += 1
        raise TtsWorkerError(CODE)

    def disabled_audio(folder, **kwargs):
        return AudioPipeline(folder, synthesizer_factory=deny, player_factory=deny, **kwargs)

    class ReopenController(NormalController):
        def send(self, *_args):
            return False

        def enable_audio(self):
            return False

        def enable_api(self):
            return False

        def set_mode(self, *_args):
            return False

        def _generation(self, *_args):
            return deny()

    application = QApplication([])
    application.setQuitOnLastWindowClosed(False)
    target = NormalTarget.prepare(root / "chat")
    controller = ReopenController(target, mode="fake", catalog=SyntheticCatalog(
        SimpleNamespace(character_id=CHARACTER)), backend_factory=deny,
        runtime=Runtime(guard=deny, registry_factory=deny), audio_factory=disabled_audio)
    window = None
    presentation_failed = False
    try:
        window = NormalWindow(controller)
        window.setEnabled(False)
        window.show()
    except BaseException:
        presentation_failed = True
        controller.begin_close()
    timer = QTimer()
    loop = QEventLoop()
    verified = False

    def observe():
        nonlocal verified
        deadline = request["deadline"]
        if controller.state == "closed":
            loop.quit()
            return
        if controller.closing:
            return
        if monotonic() >= deadline or controller.state in ("failed", "pending", "unsaved", "cleanup_unconfirmed"):
            controller.begin_close()
            return
        if not controller.idle_boundary():
            return
        try:
            turns = controller.snapshot.turns
            actual_turns = [[turn.id, turn.seq] for turn in turns]
            saved = request["before"]
            expected_lines = [text for user, speech in TURNS for text in (user, "「" + speech + "」")]
            lines = window.history.toPlainText().splitlines()
            offsets = [lines.index(text) for text in expected_lines]
            verified = (window.isVisible() and offsets == sorted(offsets)
                        and controller.snapshot.selected == saved["main_id"]
                        and controller.selected_conversation.role == "MAIN" and actual_turns == saved["turns"]
                        and len(turns) == 3 and all(turn.status == "SUCCEEDED" for turn in turns)
                        and not controller.api_enabled and not controller.audio.enabled
                        and controller.audio.physically_closed and worker_starts == 0)
        finally:
            controller.begin_close()

    timer.timeout.connect(observe)
    timer.start(10)
    while controller.state != "closed":
        try:
            loop.exec()
        except BaseException:
            presentation_failed = True
        if controller.state != "closed":
            # Shutdown stays on the same creator even if the loop was interrupted.
            presentation_failed = True
            controller.begin_close()
    timer.stop()
    at = monotonic()
    _require(not presentation_failed and verified and controller.storage.physically_closed
             and controller.audio.physically_closed and not window.isVisible() and worker_starts == 0
             and at < request["deadline"] and _db_state(root, CHARACTER) == request["before"])
    before = request["before"]
    publish_record(evidence / "reopen-child.json",
        dict(plan=request["plan"], request_sha256=request_sha, child_pid=os.getpid(), main_id=before["main_id"],
             turns=before["turns"], db_sha256=before["db_sha256"], history_verified=True,
             worker_starts=worker_starts, closed_at=at))


if __name__ == "__main__":
    if (len(sys.argv) != 4 or sys.argv[1] != "--reopen" or not sys.flags.isolated
            or not sys.flags.no_site or not sys.dont_write_bytecode):
        raise SystemExit(2)
    try:
        _reopen_child(sys.argv[2], sys.argv[3])
    except Exception:
        raise SystemExit(2) from None
