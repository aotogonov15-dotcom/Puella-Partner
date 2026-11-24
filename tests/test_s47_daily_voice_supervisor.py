"""The pilot parent gates the second GUI on durable receipts and OS process exit."""

from datetime import timedelta
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import subprocess
import sys
from time import monotonic
from types import SimpleNamespace

import pytest

from app.normal.irodori_launch import canonical
from app.normal.tts_worker import TtsWorkerError
from app.s11 import gate
from app.s11.daily_voice_ledger import DailyVoiceLedger
from scripts import s47_daily_voice_trial as trial


def _modelled_scope(root, scope):
    from app.s11.daily_voice_operator import _ORDER
    from test_s40_reference_audio import make_wav

    scope.update(chat_path=str(root / "chat"), evidence_path=str(root / "evidence"),
                 output=dict(device_id_hex="1234"), references={}, mock_turns=[])
    for alias, name, duration in (("A", "s1-akari", 1), ("B", "s1-hikari", 2)):
        path = make_wav(root.parent / f"fixture-{alias}.wav", seconds=duration)
        scope["references"][alias] = dict(character_id=name, path=str(path), bytes=path.stat().st_size,
                                          sha256=sha256(path.read_bytes()).hexdigest())
    for clip, (session, alias, action) in enumerate(_ORDER):
        speech = f"合成の台詞 {min(clip, 3)} です。"
        scope["mock_turns"].append(dict(session=session, character=alias, expected=action,
            user=f"模擬入力 {clip}", full=f"部屋を見回す。『引用です。』「{speech}」", segments=[
                dict(kind="narration", text="部屋を見回す。"), dict(kind="quote", text="引用です。"),
                dict(kind="speech", text=speech)]))
    gate.write_once(root / "fixture.json", scope)


def _modelled_gui(root, proof):
    import os
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from app.normal.irodori_launch import synthetic_launch_spec
    from app.s11 import daily_voice_operator as operator
    from test_s47_voice_operator import _Native, _Player

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    sys.addaudithook(trial._deny_external_io)
    scope = gate.decode(gate.read_bounded(root / "fixture.json"))
    launch = proof["launch"]
    lanes = (("1-A", "A"), ("1-B", "B")) if launch == 1 else (("2-A", "A"),)
    plans = []
    for lane, alias in lanes:
        reference = scope["references"][alias]
        ref = gate.FilePin(reference["path"], reference["bytes"], reference["sha256"])
        spec = replace(synthetic_launch_spec(output_root=root / "chat/audio"),
                       work_root=str(root / "workers" / lane / "runtime"))
        plans.append(SimpleNamespace(lane=lane, launch=spec, device_id_hex="1234", settings=None,
                     reference_file=ref, character_id=reference["character_id"], group_root=root,
                     scope_sha256=proof["scope_sha256"], verify_scope=lambda: scope))

    @contextmanager
    def native_factory(plans, approvals, ledger, launch, *, authorize_generation):
        native = _Native(plans, ledger, launch, authorize_generation, None)
        try:
            yield native
        finally:
            native.closed = all(peer.returned for peer in native.peers)

    players = []

    def player_factory(*args, **kwargs):
        player = _Player()
        players.append(player)
        return player

    def drive():
        window = next((w for w in app.topLevelWidgets() if isinstance(w, operator._Window) and w.isVisible()), None)
        if window is None:
            return
        pilot = window.controller.pilot
        if pilot.current and pilot.current.terminal == "completed" and players and players[-1].active:
            players[-1].finish()
        elif pilot.completed:
            window.close_button.click()
        elif window.audio_toggle_button.isEnabled():
            window.audio_toggle_button.click()
        elif window.send_button.isEnabled():
            window.send_button.click()

    app = QApplication([])
    timer = QTimer()
    timer.timeout.connect(drive)
    timer.start(5)
    try:
        return operator.run_daily_voice_gui_modelled(scope, tuple(plans), launch, proof["deadline"],
            scope_sha256=proof["scope_sha256"], native_factory=native_factory, player_factory=player_factory,
            device_reader=lambda: ("1234", ["1234"]))
    finally:
        timer.stop()


def _mock_child(root, fault):
    proof = gate.decode(sys.stdin.buffer.readline())
    launch = proof["launch"]
    if fault == "qt":
        result = _modelled_gui(root, proof)
        gate.write_once(root / "evidence" / f"gui-closed-{launch}.json", dict(
            result, schema=trial.SCHEMA, scope_sha256=proof["scope_sha256"],
            bundle_sha256=proof["bundle_sha256"], slot=proof["slot"]))
        return
    ledger = DailyVoiceLedger(root, proof["scope_sha256"])
    ledger.begin_launch(launch, deadline=proof["deadline"])
    clips = (1, 2, 3) if launch == 1 else (4,)
    turns = (0, 1, 2, 3) if launch == 1 else (4,)
    for clip in clips:
        ledger.reserve("generate", clip, frame_sha256=format(clip, "064x"))
        ledger.reserve("play", clip, playback_id=format(clip, "032x"), wav_sha256=format(clip, "064x"))
    ledger.finish_launch()
    if fault != "missing":
        conversations = {"A": "b" * 32, "B": "c" * 32}
        scope = gate.decode(gate.read_bounded(root / "fixture.json"))
        saves = []
        for index in turns:
            turn = scope["mock_turns"][index]
            character = turn["character"]
            saves.append(dict(index=index, character=character, conversation_id=conversations[character],
                              turn_id=format(index, "032x"), generation=format(index + 10, "032x"),
                              full_sha256=sha256(canonical(turn["full"])).hexdigest(),
                              speech_sha256=sha256(canonical(turn["segments"][-1]["text"])).hexdigest()))
        plays = [dict(clip=clip, playback_id=format(clip + 20, "032x"), wav_sha256=format(clip, "064x"),
                      output_path_sha256=format(clip + 4, "064x"),
                      terminal="cancelled" if clip in (1, 2) else "completed") for clip in clips]
        actions = [dict(clip=record["clip"], playback_id=record["playback_id"], pcm_processed_us=1, pcm_duration_us=2,
                        action=scope["mock_turns"][record["clip"]]["expected"]) for record in plays
                   if record["terminal"] == "cancelled" and fault != "partial"]
        gate.write_once(root / "evidence" / f"gui-closed-{launch}.json", dict(
            schema=trial.SCHEMA, scope_sha256=proof["scope_sha256"], bundle_sha256=proof["bundle_sha256"],
            slot=proof["slot"], launch=launch, store_id="a" * 32, conversations=conversations,
            storage_closed=True, audio_closed=True, player_closed=True, native_closed=fault != "owner",
            generated_wavs_absent=True, off_at_start=True,
            saved_turns=saves, playbacks=plays, actions=actions, fixture_posts=len(turns)))
    raise SystemExit(4 if fault == "exit" else 0)


@pytest.mark.parametrize("fault", [None, "qt", "exit", "missing", "owner", "partial"])
def test_supervisor_uses_two_distinct_process_launches_only_after_verified_return(tmp_path, fault):
    root = tmp_path / "pilot"
    (root / "evidence").mkdir(parents=True)
    today = trial.datetime.now(trial.JST)
    scope = dict(run_root=str(root), deadline=dict(latest_first_launch=(today + timedelta(minutes=5)).isoformat(),
                 latest_close=(today + timedelta(minutes=20)).isoformat(),
                 stop_new_actions_before_close_seconds=120), limits=dict(mock_posts=[4, 1]))
    if fault == "qt" and sys.platform != "win32":
        pytest.skip("Windows reference WAV ownership")
    _modelled_scope(root, scope)
    approval = trial.ApprovedDailyVoicePilot("e" * 40, "f" * 64, trial.SCOPE_SHA256, True, True, True, True, True)
    launched = []

    def launch_child(proof):
        launched.append(proof["launch"])
        if proof["launch"] == 2:
            assert (root / "evidence/gui-returned-1.json").is_file()
        fixture = Path(__file__).absolute()
        source = ("import runpy,sys; sys.path[:0]=[sys.argv[1],sys.argv[1]+'/tests']; "
                  "runpy.run_path(sys.argv[2])['_mock_child'](__import__('pathlib').Path(sys.argv[3]),sys.argv[4])")
        child = subprocess.run([sys.executable, "-I", "-B", "-c", source, str(fixture.parents[1]),
                                str(fixture), str(root), fault or "none"],
                               input=canonical(proof) + b"\n", capture_output=True, timeout=15)
        if fault == "qt" and child.returncode:
            pytest.fail(child.stderr.decode("utf-8", errors="replace"))
        trial._require(child.returncode == 0, "s47_gui_process_not_returned")

    def run():
        fingerprints = {1: ["a" * 64, "b" * 64], 2: ["c" * 64]}
        trial._supervise(scope, approval, fingerprints, monotonic() + 1000, today.date().isoformat(),
                         launch_child, lambda *_: None)

    if fault in (None, "qt"):
        run()
        assert launched == [1, 2]
        assert (root / "evidence/gui-returned-2.json").is_file()
        with pytest.raises(FileExistsError):
            run()
        assert launched == [1, 2]
    else:
        with pytest.raises((TtsWorkerError, OSError)):
            run()
        assert launched == [1]
        assert not (root / "evidence/gui-authority-2.json").exists()
