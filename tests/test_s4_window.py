"""Operator decisions reuse S1 GUI; the trial's requests remain fixed."""
from threading import Event
import pytest
from app.s1.model import TerminalWrite
from app.s4.window import TrialWindow
from test_s1_gui import wait
from test_s4_runner import rehearsal, prohibit_network_and_credentials, finished


def test_trial_view_locks_input_and_send_and_can_abort_without_new_http(qapp,rehearsal):
    trial=rehearsal(paused=True)
    window=TrialWindow(trial)
    assert window.editor.isReadOnly() and not window.send_button.isEnabled()
    assert not window.conversation_box.isEnabled()
    assert 'CLOSED' in window.windowTitle() and trial.plan.inputs[0] in window.editor.toPlainText()
    window.stop_button.click()
    result=finished(qapp,trial)
    assert not result['trial_passed'] and result['post_attempts']==0
    window.deleteLater()


def test_unsaved_operator_decision_remains_available_without_opening_trial_scope(qapp,rehearsal):
    fault=[True]
    rehearsal.faults.append(fault)
    def hook(stage,command,connection):
        if fault[0] and stage=='before_commit' and isinstance(command,TerminalWrite):
            raise OSError('synthetic save fault')
    trial=rehearsal(hook=hook)
    window=TrialWindow(trial)
    wait(qapp,lambda:trial.controller.state=='unsaved')
    retained=trial.controller.unsaved_text
    assert retained and window.copy_button.isEnabled() and window.discard_button.isEnabled()
    assert window.retry_button.isEnabled() and not window.send_button.isEnabled()
    assert window.unsaved.toPlainText()==retained
    fault[0]=False
    window.retry_button.click()
    result=finished(qapp,trial)
    assert result['normal_exit'] and not result['trial_passed'] and result['post_attempts']==1
    window.deleteLater()


def test_close_requests_trial_abort_and_does_not_invent_normal_exit_while_pending(qapp,rehearsal):
    entered,release=Event(),Event()
    rehearsal.gates.append(release)
    def hook(stage,command,connection):
        if stage=='before_commit' and isinstance(command,TerminalWrite):
            entered.set();assert release.wait(4)
    trial=rehearsal(hook=hook)
    window=TrialWindow(trial)
    wait(qapp,entered.is_set)
    window.show();window.close()
    assert not trial.summary()['normal_exit'] and not window.send_button.isEnabled()
    release.set()
    result=finished(qapp,trial)
    assert result['normal_exit'] and not result['trial_passed'] and result['post_attempts']==1
    window.deleteLater()


def test_synthetic_windows_resume_aborts_trial_before_any_send(qapp,rehearsal):
    import ctypes,os
    if os.name!='nt':pytest.skip('Windows native-message contract')
    from ctypes.wintypes import MSG
    from app.s1.window import SleepFilter
    trial=rehearsal(paused=True)
    window=TrialWindow(trial)
    native=MSG();native.message=0x0218;native.wParam=7
    sleep_filter=SleepFilter(trial)
    assert sleep_filter.nativeEventFilter(b'windows_generic_MSG',ctypes.addressof(native))==(False,0)
    result=finished(qapp,trial)
    assert result['normal_exit'] and not result['trial_passed'] and result['post_attempts']==0
    window.deleteLater()
