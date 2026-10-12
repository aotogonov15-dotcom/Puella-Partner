"""Native cleanup is forbidden during the exact shutdown callback/API frame."""

import pytest
from PySide6.QtTest import QTest
from shiboken6 import isValid

from app.services.tts_service import TtsService


def test_shutdown_completion_callback_never_authorizes_native_disposal(qapp, tmp_path):
    service = TtsService(output_dir=tmp_path / "wav", parent=qapp)
    native = service._process
    completed = []
    observations = []

    def observe():
        if service._shutdown_completion_active:
            observations.append(service.is_quiescent())
            assert not service.is_quiescent() and isValid(native)
            with pytest.raises(RuntimeError, match="physical ownership"):
                service.dispose_qt_resources()

    def finished():
        completed.append(1)
        observe()
        service.shutdown()  # same owner reentry; no second completion claim
        QTest.qWait(30)  # allow real queued cleanup observations inside callback
        assert isValid(service) and isValid(native) and not service.is_quiescent()

    service.quiescence_changed.connect(observe)
    service.shutdown_finished.connect(finished)
    service.shutdown()
    assert completed == [1] and observations and not any(observations)
    assert service.is_quiescent() and service.close_owned_wav_registry()
    assert service.dispose_qt_resources() and not isValid(service) and not isValid(native)
