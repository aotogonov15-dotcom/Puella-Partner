"""S22 regression: input changes must preserve normal GUI admission gates."""
import pytest
from test_normal_window import gui,no_live_io
from test_s1_gui import wait

@pytest.mark.parametrize("mode",["fake","http-offline","openai"])
def test_first_route_typing_recomputes_send_gate_without_another_operation(qapp,gui,tmp_path,mode):
    from app.normal.storage import NormalTarget,NormalStore
    from app.normal.controller import NormalController
    from app.normal.window import NormalWindow
    target=NormalTarget.prepare(tmp_path/"existing-normal",create=True)
    store=NormalStore(target);store.open()
    try:assert store.create_main("s1-akari").outcome=="committed"
    finally:assert store.close()
    c=NormalController(NormalTarget.prepare(target.root),mode=mode)
    gui.controllers.append(c)
    assert c.state=="starting"
    # Match app.normal entry: construct the window before async startup settles.
    w=NormalWindow(c);gui.windows.append(w)
    wait(qapp,lambda:c.presentation_ready and c.idle_boundary())
    w.editor.setPlainText("初回画面の合成入力")
    assert w.send_button.isEnabled()==(mode!="openai")
    w.editor.setPlainText("貼付けた合成入力\n二行目")
    assert w.send_button.isEnabled()==(mode!="openai")
    assert not c.api_enabled and not c.audio.enabled
    assert not c.snapshot.turns and c.active is None

@pytest.mark.parametrize("mode",["fake","http-offline"])
def test_input_changes_do_not_bypass_navigation_unknown_or_character_draft(qapp,gui,mode):
    c,w=gui(mode=mode)
    wait(qapp,lambda:c.presentation_ready and c.idle_boundary())
    c.presentation_ready=False
    w.editor.setPlainText("表示確認前の合成入力")
    assert not w.send_button.isEnabled() and c.active is None
    c.presentation_ready=True
    c._conversation_unconfirmed=True
    w.editor.setPlainText("保存結果UNKNOWNの合成入力")
    assert not w.send_button.isEnabled() and c.active is None
    c._conversation_unconfirmed=False
    w.new_character_button.click()
    assert w._new_character_draft
    w.editor.setPlainText("未保存新規キャラの合成入力")
    assert not w.send_button.isEnabled() and c.active is None
    # Let the fixture close without an unrelated unsaved-character prompt.
    w._character_dirty=False

def test_input_changes_do_not_bypass_session_limit(qapp,gui):
    c,w=gui(mode="http-offline")
    wait(qapp,lambda:c.presentation_ready and c.idle_boundary())
    c.session_requests_used=c.preferences.max_session_requests
    w.editor.setPlainText("要求枠を使い切った後の合成入力")
    assert not w.send_button.isEnabled() and c.active is None
