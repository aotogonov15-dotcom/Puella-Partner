"""Real Qt + stdlib Fake only: worker diagnostics must not enter normal logs."""

import json
import logging

from test_tts_service import reference_audio, service_factory, wait_until


def test_worker_stderr_body_and_reference_stay_out_of_ordinary_logs(
    qapp, service_factory, reference_audio, caplog,
):
    service = service_factory()
    results, diagnostics = [], []
    service.generation_succeeded.connect(results.append)
    service.stderr_received.connect(diagnostics.append)
    canary = "synthetic-private-tts-canary"

    with caplog.at_level(logging.INFO, logger="app.services.tts_service"):
        service.generate(canary, reference_audio)
        wait_until(qapp, lambda: len(results) == 1)
        service.shutdown_and_wait()
    # Positive control: the actual Fake emitted both values. Existing private
    # diagnostics and their synchronous callbacks remain unchanged.
    raw_diagnostics = "".join(diagnostics)
    requests = [json.loads(line.removeprefix("REQUEST:"))
                for line in raw_diagnostics.splitlines() if line.startswith("REQUEST:")]
    generated = [request for request in requests if request["type"] == "generate"]
    assert len(generated) == 1
    assert generated[0]["text"] == canary
    assert generated[0]["reference_audio"] == str(reference_audio)
    assert canary in service.stderr_tail
    assert canary not in caplog.text
    assert str(reference_audio) not in caplog.text
    assert json.dumps(str(reference_audio))[1:-1] not in caplog.text
    assert "REQUEST:" not in caplog.text
    drained = [record for record in caplog.records
               if record.msg == "Irodori-TTS worker stderr drained (bytes=%s)"]
    assert drained and all(len(record.args) == 1 and type(record.args[0]) is int
                           and record.args[0] > 0 for record in drained)
    assert service.is_quiescent()


def test_large_stderr_still_drains_and_stale_callback_cannot_publish(
    qapp, service_factory, reference_audio, caplog,
):
    service = service_factory()
    results, diagnostics = [], []
    service.generation_succeeded.connect(results.append)
    service.stderr_received.connect(diagnostics.append)

    with caplog.at_level(logging.INFO, logger="app.services.tts_service"):
        service.generate("__stderr__", reference_audio)
        wait_until(qapp, lambda: len(results) == 1)
        worker = service._current_worker
        assert worker is not None
        service.shutdown_and_wait()
        prior = len(diagnostics), len(caplog.records)
        service._drain_stderr(worker)  # Exact retired generation, no new process.
        assert (len(diagnostics), len(caplog.records)) == prior

    assert sum(len(text) for text in diagnostics) >= 262_144
    assert len(service.stderr_tail) <= 16_384
    assert "x" * 100 not in caplog.text
    assert service.is_quiescent()
