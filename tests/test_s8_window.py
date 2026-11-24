"""S8 normal GUI controls with a resource-free audio protocol spy.

No real player/device, Registry, credentials, network, TTS or GPU is used.
The audio pipeline's own synthesis/order tests are separate.
"""
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
import pytest

from app.normal.controller import NormalController
from app.normal.storage import NormalTarget
from app.normal.window import NormalWindow
from test_normal_window import no_live_io
from test_s1_gui import wait
from normal_test_setup import ensure_mains


class SpyAudio:
    """The audio boundary records commands while owning no device or worker."""
    def __init__(self):
        self.enabled = False
        self.ready = False
        self.can_stop = False
        self.busy = False
        self.physically_closed = True
        self.cleanup_unconfirmed = False
        self.can_retry_cleanup = False
        self.message = "音声は無効です。"
        self.revision = 0
        self.calls = []
        self.hold_close = False
        self.fail_delta = False

    def _changed(self, name, *args):
        self.calls.append((name, *args))
        self.revision += 1

    def enable(self, character_id):
        self.enabled = self.ready = True
        self.physically_closed = False
        self.message = "Fake音声の準備ができました。"
        self._changed("enable", character_id)
        return True

    def disable(self):
        self.cancel()
        self.enabled = self.ready = False
        self.physically_closed = True
        self.message = "音声は無効です。"
        self._changed("disable")

    def accepted(self, generation, character_id):
        if self.enabled:
            self.can_stop = self.busy = True
        self._changed("accepted", generation, character_id)

    def delta(self, generation, text):
        if self.fail_delta:
            raise RuntimeError("synthetic-private-audio-failure-body")
        self._changed("delta", generation)

    def complete(self, generation, text):
        self._changed("complete", generation)
        # Keep an audio tail after the text has fully saved.
        if self.enabled:
            self.can_stop = self.busy = True
            self.message = "確認音を再生中です。"

    def failed(self, generation):
        self.cancel()
        self._changed("failed", generation)

    def cancel(self):
        self.can_stop = self.busy = False
        self.message = "音声を停止しました。"
        self._changed("cancel")

    def poll(self):
        pass

    def begin_close(self):
        self.enabled = self.ready = self.can_stop = False
        self.physically_closed = not self.hold_close
        self.cleanup_unconfirmed = self.can_retry_cleanup = self.hold_close
        self.message = "音声の終了未確認です。" if self.hold_close else "音声は終了しました。"
        self._changed("begin_close")

    def retry_cleanup(self):
        self.hold_close = False
        self.enabled = self.ready = self.can_stop = self.busy = False
        self.cleanup_unconfirmed = self.can_retry_cleanup = False
        self.physically_closed = True
        self.message = "音声は終了しました。"
        self._changed("retry_cleanup")


@pytest.fixture
def ui(qapp, tmp_path):
    made = []
    def create(*, mode="fake", audio=None):
        audio = SpyAudio() if audio is None else audio
        target = NormalTarget.prepare(tmp_path / ("ui-" + str(len(made))), create=True)
        controller = NormalController(target, mode=mode, close_timeout=.03,
            audio_factory=lambda root, parent=None: audio)
        made.append((controller, None, audio))
        wait(qapp, controller.idle_boundary)
        ensure_mains(qapp, controller)
        audio.calls.clear()  # Begin observations after explicit conversation setup.
        window = NormalWindow(controller)
        made[-1] = (controller, window, audio)
        window.show()
        qapp.processEvents()
        return controller, window, audio
    yield create
    for c, w, audio in made:
        audio.retry_cleanup()
        c.retry_audio_cleanup()
        if c.state != "closed":
            c.begin_close()
            wait(qapp, lambda: c.state == "closed", timeout=6)
        if w is not None:
            w._character_dirty = False
            w.close()
            w.deleteLater()


def send_and_save(qapp, c, w, text="合成の音声会話"):
    w.editor.setPlainText(text)
    w.send_button.click()
    wait(qapp, lambda: c.idle_boundary() and bool(c.snapshot.turns))
    assert c.snapshot.turns[-1].status == "SUCCEEDED"


def test_fake_audio_starts_disabled_and_enable_displays_ready_without_a_turn(qapp, ui):
    c, w, audio = ui()
    assert not audio.enabled and not audio.ready and not audio.calls
    assert "テキスト専用" not in c.message
    assert "鳴ります" in w.audio_status.text()
    assert w.audio_toggle_button.isEnabled() and not w.stop_button.isEnabled()
    before = c.preferences
    w.audio_toggle_button.click()
    assert audio.enabled and audio.ready
    assert "READY" in w.audio_status.text()
    assert "無効化" in w.audio_toggle_button.text()
    assert audio.calls == [("enable", c.snapshot.conversations[0].character_id)]
    assert not c.snapshot.turns and c.preferences == before and not c.api_enabled


def test_audio_activation_does_not_enable_paid_api_or_change_api_consent(qapp, ui):
    c, w, audio = ui(mode="openai")
    assert not c.api_enabled and not w.api_consent.isChecked()
    w.audio_toggle_button.click()
    assert audio.enabled and audio.ready
    assert c.mode == "openai" and not c.api_enabled
    assert not w.api_consent.isChecked() and not w.send_button.isEnabled()
    assert "CLOSED" in w.connection_status.text()


def test_audio_only_tail_can_stop_without_replacing_saved_text(qapp, ui):
    c, w, audio = ui()
    w.audio_toggle_button.click()
    send_and_save(qapp, c, w)
    saved = c.snapshot.turns
    assert c.active is None and audio.can_stop and w.stop_button.isEnabled()
    assert c.can_send  # Audio completion is not a text admission barrier.
    w.show()
    button = w.stop_button
    center = button.rect().center()
    QTest.mousePress(button, Qt.MouseButton.LeftButton, pos=center)
    assert button.isDown()
    w.render()
    assert button.isDown()
    QTest.mouseRelease(button, Qt.MouseButton.LeftButton, pos=center)
    assert not audio.can_stop and not w.stop_button.isEnabled()
    assert c.snapshot.turns == saved and saved[-1].assistant
    assert any(call[0] == "cancel" for call in audio.calls)


def test_audio_can_be_disabled_during_text_generation_without_losing_success(qapp, ui):
    c, w, audio = ui()
    w.audio_toggle_button.click()
    w.editor.setPlainText("音声を途中で無効化する合成入力")
    w.send_button.click()
    wait(qapp, lambda: c.active is not None and c.active.worker is not None)
    assert w.audio_toggle_button.isEnabled() and "無効化" in w.audio_toggle_button.text()
    w.audio_toggle_button.click()
    assert not audio.enabled
    wait(qapp, lambda: c.idle_boundary() and bool(c.snapshot.turns))
    assert c.snapshot.turns[-1].status == "SUCCEEDED" and c.snapshot.turns[-1].assistant
    assert not w.stop_button.isEnabled()


def test_audio_enable_is_unavailable_during_a_text_request(qapp, ui):
    c, w, audio = ui()
    w.editor.setPlainText("テキスト生成中に有効化しない")
    w.send_button.click()
    wait(qapp, lambda: c.active is not None and c.active.worker is not None)
    assert not w.audio_toggle_button.isEnabled()
    w.audio_toggle_button.click()
    assert not audio.enabled and all(call[0] != "enable" for call in audio.calls)
    wait(qapp, c.idle_boundary)


def test_audio_callback_failure_has_safe_guidance_and_text_still_saves(qapp, ui):
    c, w, audio = ui()
    w.audio_toggle_button.click()
    audio.fail_delta = True
    send_and_save(qapp, c, w)
    assert c.snapshot.turns[-1].assistant and c.can_send
    assert "テキストは継続" in w.audio_status.text()
    assert "synthetic-private-audio-failure" not in w.audio_status.text()
    assert c.state == "idle"
    assert not c.audio_ready and c.audio_cleanup_unconfirmed
    assert "UNKNOWN" in w.audio_status.text() and "READY" not in w.audio_status.text()
    # Faulted observers may still be disabled; recovery requires an explicit
    # physical-close witness followed by the audio-only retry action.
    assert w.audio_toggle_button.isEnabled()
    w.audio_toggle_button.click()
    assert not audio.enabled and c.audio_cleanup_unconfirmed
    assert w.audio_retry_button.isVisible() and w.audio_retry_button.isEnabled()
    assert not w.audio_toggle_button.isEnabled()
    w.audio_retry_button.click()
    assert not c.audio_cleanup_unconfirmed and w.audio_toggle_button.isEnabled()


def test_audio_close_unknown_keeps_window_and_db_until_audio_retry(qapp, ui):
    c, w, audio = ui()
    w.audio_toggle_button.click()
    audio.hold_close = True
    w.close_button.click()
    wait(qapp, lambda: audio.cleanup_unconfirmed)
    assert c.closing and c.state != "closed" and not c.storage.physically_closed
    assert w.isVisible() and "UNKNOWN" in w.audio_status.text()
    assert w.audio_retry_button.isVisible() and w.audio_retry_button.isEnabled()
    assert not w.audio_toggle_button.isEnabled()
    w.audio_retry_button.click()
    wait(qapp, lambda: c.state == "closed")
    assert c.storage.physically_closed and audio.physically_closed
    assert any(call[0] == "retry_cleanup" for call in audio.calls)


def test_compact_audio_controls_remain_inside_the_normal_window(qapp, ui):
    c, w, audio = ui()
    w.resize(640, 760)
    qapp.processEvents()
    button = w.audio_toggle_button
    pos = button.mapTo(w, QPoint(0, 0))
    assert pos.x() >= 0 and pos.x() + button.width() <= w.width()
    assert pos.y() >= 0 and pos.y() + button.height() <= w.height()
    assert w.history.height() > 0
