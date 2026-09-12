from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from app.services.assistant_speech_pipeline import (
    AssistantSpeechPipeline,
    SpeechChunkStatus,
    SpeechInteractionStatus,
)
from app.services.audio_playback_queue import (
    PlaybackQueueItem,
    PlaybackQueueReleased,
    PlaybackQueueStarted,
    PlaybackQueueTerminal,
)
from app.services.tts_service import (
    CancelPendingResult,
    TtsAcceptedRequestIdentity,
    TtsCancellation,
    TtsFailure,
    TtsGenerationResult,
)


SENTENCES = (
    "これは一番目に読み上げる十分に長い文章です。",
    "これは二番目に読み上げる十分に長い文章です。",
    "これは三番目に読み上げる十分に長い文章です。",
    "これは四番目に読み上げる十分に長い文章です。",
)


class FakeTtsService(QObject):
    generation_succeeded = Signal(object)
    generation_failed = Signal(object)
    generation_cancelled = Signal(object)
    generation_request_accepted = Signal(object)
    request_physically_completed = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[dict[str, object]] = []
        self.pending: list[str] = []
        self.identities: dict[str, TtsAcceptedRequestIdentity] = {}
        self.active_id: str | None = None
        self.sync_failure: TtsFailure | None = None
        self.on_generate: object | None = None
        self.referenced: list[tuple[str, Path]] = []
        self.released: list[Path] = []
        self.discarded: list[tuple[str, str]] = []
        self.reference_result = True
        self._closing = False

    @property
    def is_closing(self) -> bool:
        return self._closing

    def shutdown(self) -> None:
        self._closing = True

    def generate(
        self,
        text: str,
        reference_audio: Path,
        settings: object,
        *,
        request_id: str,
    ) -> str:
        self.requests.append(
            {
                "text": text,
                "reference_audio": reference_audio,
                "settings": dict(settings),
                "request_id": request_id,
            }
        )
        if self.sync_failure is not None:
            self.generation_failed.emit(
                TtsFailure(request_id, self.sync_failure.code, self.sync_failure.message)
            )
            return request_id
        identity = TtsAcceptedRequestIdentity(
            request_id,
            f"reservation-{request_id}",
        )
        self.identities[request_id] = identity
        self.pending.append(request_id)
        self.generation_request_accepted.emit(identity)
        if callable(self.on_generate):
            self.on_generate(request_id)
        return request_id

    def cancel_pending(self, request_ids: tuple[str, ...]) -> CancelPendingResult:
        removed = tuple(request_id for request_id in request_ids if request_id in self.pending)
        self.pending = [request_id for request_id in self.pending if request_id not in removed]
        for request_id in removed:
            identity = self.identities[request_id]
            self.generation_cancelled.emit(
                TtsCancellation(
                    request_id,
                    "pending_cancelled",
                    accepted_request=identity,
                )
            )
            self.request_physically_completed.emit(identity)
        active = tuple(
            request_id for request_id in request_ids if request_id == self.active_id
        )
        return CancelPendingResult(
            removed,
            active,
            tuple(
                request_id
                for request_id in request_ids
                if request_id not in removed and request_id not in active
            ),
        )

    def succeed(self, request_id: str, path: Path | None = None) -> TtsGenerationResult:
        self.pending = [candidate for candidate in self.pending if candidate != request_id]
        if self.active_id == request_id:
            self.active_id = None
        result = TtsGenerationResult(
            request_id,
            path or Path(f"{request_id}.wav"),
            1,
            0.1,
            self.identities[request_id].reservation_key,
        )
        self.generation_succeeded.emit(result)
        self.request_physically_completed.emit(self.identities[request_id])
        return result

    def fail(
        self,
        request_id: str,
        code: str = "generation_failed",
        *,
        physically_complete: bool = True,
    ) -> None:
        self.pending = [candidate for candidate in self.pending if candidate != request_id]
        if self.active_id == request_id:
            self.active_id = None
        self.generation_failed.emit(
            TtsFailure(
                request_id,
                code,
                "fake failure",
                accepted_request=self.identities[request_id],
            )
        )
        if physically_complete:
            self.complete_physically(request_id)

    def complete_physically(self, request_id: str) -> None:
        self.request_physically_completed.emit(self.identities[request_id])

    def reference_generated_output(self, request_id: str, path: Path) -> bool:
        self.referenced.append((request_id, path))
        return self.reference_result

    def release_generated_output(self, path: Path) -> bool:
        self.released.append(path)
        return True

    def discard_generated_output(self, request_id: str, *, reservation_key: str) -> bool:
        self.discarded.append((request_id, reservation_key))
        return True


class FakePlaybackQueue(QObject):
    item_started = Signal(object)
    item_released = Signal(object)
    item_terminal = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.enqueued: list[PlaybackQueueItem] = []
        self.clear_calls = 0
        self.cancel_calls: list[tuple[str, ...]] = []

    def enqueue(self, path: Path, *, item_id: str) -> str:
        self.enqueued.append(PlaybackQueueItem(item_id, path.resolve(strict=False)))
        return item_id

    def clear_and_stop(self) -> None:
        self.clear_calls += 1
        queued = tuple(self.enqueued)
        self.enqueued.clear()
        for item in queued:
            self.item_terminal.emit(
                PlaybackQueueTerminal(item, None, "cancelled", "queue_cleared")
            )

    def cancel_items(self, item_ids: tuple[str, ...]) -> tuple[PlaybackQueueItem, ...]:
        requested = frozenset(dict.fromkeys(item_ids))
        self.cancel_calls.append(tuple(item_ids))
        removed = tuple(
            item for item in self.enqueued if item.item_id in requested
        )
        self.enqueued = [
            item for item in self.enqueued if item.item_id not in requested
        ]
        for item in removed:
            self.item_terminal.emit(
                PlaybackQueueTerminal(item, None, "cancelled", "item_cancelled")
            )
        return removed

    def start(self, position: int = 0) -> None:
        item = self.enqueued[position]
        self.item_started.emit(PlaybackQueueStarted(item, f"play-{item.item_id}"))

    def finish(self, position: int = 0, outcome: str = "completed") -> None:
        item = self.enqueued.pop(position)
        self.item_released.emit(
            PlaybackQueueReleased(item, f"play-{item.item_id}")
        )
        self.item_terminal.emit(
            PlaybackQueueTerminal(
                item,
                f"play-{item.item_id}",
                outcome,
                "playback broke" if outcome == "failed" else None,
            )
        )


def make_pipeline(**limits: int) -> tuple[AssistantSpeechPipeline, FakeTtsService, FakePlaybackQueue]:
    tts = FakeTtsService()
    queue = FakePlaybackQueue()
    pipeline = AssistantSpeechPipeline(  # type: ignore[arg-type]
        tts, queue, **limits  # type: ignore[arg-type]
    )
    return pipeline, tts, queue


def begin(pipeline: AssistantSpeechPipeline, interaction_id: str = "A") -> None:
    pipeline.begin_interaction(
        interaction_id,
        reference_audio=Path("voice-a.wav"),
        settings={"seed": 1},
    )


def stream_sentences(
    pipeline: AssistantSpeechPipeline,
    count: int,
    interaction_id: str = "A",
) -> str:
    text = "".join(SENTENCES[:count])
    pipeline.feed_delta(interaction_id, text)
    pipeline.finish_interaction(interaction_id, text)
    return text


def request_ids(tts: FakeTtsService) -> list[str]:
    return [str(request["request_id"]) for request in tts.requests]


def physical_request_ids(pipeline: AssistantSpeechPipeline) -> set[str]:
    return {
        identity.request_id for identity in pipeline._physical_tts_requests
    }


def test_shutdown_reentrancy_invalidates_in_progress_and_nested_begins(
    qapp: QApplication,
) -> None:
    for iteration in range(10):
        pipeline, tts, _queue = make_pipeline(ahead_chunks=1)
        assert pipeline.begin_interaction(
            f"A-{iteration}",
            reference_audio=Path("voice-a.wav"),
        )
        stream_sentences(pipeline, 1, f"A-{iteration}")
        original_request_count = len(tts.requests)
        nested_results: list[bool] = []

        def shutdown_and_try_nested_begin(cancellation: TtsCancellation) -> None:
            if cancellation.request_id != request_ids(tts)[0]:
                return
            pipeline.shutdown()
            nested_results.append(
                pipeline.begin_interaction(
                    f"C-{iteration}",
                    reference_audio=Path("voice-c.wav"),
                )
            )

        tts.generation_cancelled.connect(shutdown_and_try_nested_begin)
        committed = pipeline.begin_interaction(
            f"B-{iteration}",
            reference_audio=Path("voice-b.wav"),
        )

        assert not committed
        assert nested_results == [False]
        assert not pipeline.accepts_new_interactions
        assert pipeline.current_interaction_id is None
        assert pipeline.interaction_status(f"B-{iteration}") is None
        assert pipeline.interaction_status(f"C-{iteration}") is None
        assert pipeline.is_quiescent()

        pipeline.feed_delta(f"B-{iteration}", SENTENCES[0])
        pipeline.finish_interaction(f"B-{iteration}", SENTENCES[0])
        pipeline.shutdown()
        assert len(tts.requests) == original_request_count
        assert pipeline.is_quiescent()


def test_logical_failure_keeps_old_physical_ahead_slot_until_completion(
    qapp: QApplication,
) -> None:
    for iteration in range(10):
        pipeline, tts, _queue = make_pipeline(ahead_chunks=2)
        a_id = f"A-{iteration}"
        b_id = f"B-{iteration}"
        assert pipeline.begin_interaction(
            a_id,
            reference_audio=Path("voice-a.wav"),
        )
        stream_sentences(pipeline, 1, a_id)
        old_request_id = request_ids(tts)[0]
        tts.pending.remove(old_request_id)
        tts.active_id = old_request_id

        assert pipeline.begin_interaction(
            b_id,
            reference_audio=Path("voice-b.wav"),
        )
        stream_sentences(pipeline, 3, b_id)
        assert len(tts.requests) == 2
        assert len(pipeline._physical_tts_requests) == 2

        tts.fail(
            old_request_id,
            code="generation_timeout",
            physically_complete=False,
        )
        assert len(tts.requests) == 2
        assert old_request_id in physical_request_ids(pipeline)
        assert pipeline.interaction_status(b_id) is SpeechInteractionStatus.ACTIVE

        tts.complete_physically(old_request_id)
        assert len(tts.requests) == 3
        assert old_request_id not in physical_request_ids(pipeline)
        assert len(pipeline._physical_tts_requests) == 2

        # Duplicate physical completion and late logical callbacks from A are
        # identity-isolated and cannot release another slot or fail B.
        tts.complete_physically(old_request_id)
        tts.generation_failed.emit(
            TtsFailure(old_request_id, "stale_failure", "late old failure")
        )
        tts.succeed(old_request_id, Path(f"late-{iteration}.wav"))
        assert len(tts.requests) == 3
        assert len(pipeline._physical_tts_requests) == 2
        assert pipeline.interaction_status(b_id) is SpeechInteractionStatus.ACTIVE

        pipeline.shutdown()
        assert pipeline.is_quiescent()


def test_duplicate_rejection_and_stale_completion_cannot_release_old_slot(
    qapp: QApplication,
) -> None:
    for iteration in range(10):
        pipeline, tts, _queue = make_pipeline(ahead_chunks=2)
        a_id = f"accepted-A-{iteration}"
        b_id = f"new-B-{iteration}"
        assert pipeline.begin_interaction(a_id, reference_audio=Path("voice-a.wav"))
        stream_sentences(pipeline, 1, a_id)
        old_request_id = request_ids(tts)[0]
        old_identity = tts.identities[old_request_id]
        tts.pending.remove(old_request_id)
        tts.active_id = old_request_id

        # A rejected request object with the same caller ID cannot fail the
        # accepted A chunk while it is still logically active.
        tts.generation_failed.emit(
            TtsFailure(
                old_request_id,
                "duplicate_request_id",
                "rejected duplicate",
            )
        )
        assert pipeline.interaction_status(a_id) is SpeechInteractionStatus.ACTIVE
        assert old_identity in pipeline._physical_tts_requests

        assert pipeline.begin_interaction(b_id, reference_audio=Path("voice-b.wav"))
        stream_sentences(pipeline, 3, b_id)
        assert len(tts.requests) == 2
        assert len(pipeline._physical_tts_requests) == 2

        # Neither the logical rejection nor a forged/stale physical identity
        # sharing the same textual ID can release accepted A's slot.
        tts.generation_failed.emit(
            TtsFailure(
                old_request_id,
                "duplicate_request_id",
                "rejected duplicate",
            )
        )
        tts.request_physically_completed.emit(
            TtsAcceptedRequestIdentity(
                old_request_id,
                f"rejected-reservation-{iteration}",
            )
        )
        assert old_identity in pipeline._physical_tts_requests
        assert len(tts.requests) == 2

        tts.complete_physically(old_request_id)
        assert old_identity not in pipeline._physical_tts_requests
        assert len(tts.requests) == 3
        assert len(pipeline._physical_tts_requests) == 2

        # Exact duplicates after settlement are inert and cannot free B.
        tts.request_physically_completed.emit(old_identity)
        assert len(tts.requests) == 3
        assert len(pipeline._physical_tts_requests) == 2
        assert pipeline.interaction_status(b_id) is SpeechInteractionStatus.ACTIVE

        pipeline.shutdown()
        assert pipeline.is_quiescent()


def test_physical_completion_requires_exact_accepted_identity(
    qapp: QApplication,
) -> None:
    for iteration in range(10):
        pipeline, tts, _queue = make_pipeline(ahead_chunks=1)
        interaction_id = f"identity-authority-{iteration}"
        assert pipeline.begin_interaction(
            interaction_id,
            reference_audio=Path("voice-a.wav"),
        )
        stream_sentences(pipeline, 1, interaction_id)
        request_id = request_ids(tts)[0]
        exact_identity = tts.identities[request_id]
        wrong_identity = TtsAcceptedRequestIdentity(
            request_id,
            f"wrong-reservation-{iteration}",
        )

        tts.request_physically_completed.emit(request_id)
        tts.request_physically_completed.emit(wrong_identity)

        assert pipeline._physical_tts_requests == {exact_identity}
        assert not pipeline.is_quiescent()

        tts.request_physically_completed.emit(exact_identity)
        tts.request_physically_completed.emit(exact_identity)

        assert pipeline._physical_tts_requests == set()
        pipeline.shutdown()
        assert pipeline.is_quiescent()


def test_quiescence_waits_for_physical_tts_and_playback_responsibilities(
    qapp: QApplication,
) -> None:
    pipeline, tts, _queue = make_pipeline(ahead_chunks=1)
    changes: list[bool] = []
    pipeline.quiescence_changed.connect(lambda: changes.append(pipeline.is_quiescent()))

    begin(pipeline)
    stream_sentences(pipeline, 1)
    request_id = request_ids(tts)[0]
    tts.pending.remove(request_id)
    tts.active_id = request_id
    pipeline.shutdown()

    assert not pipeline.accepts_new_interactions
    assert not pipeline.is_quiescent()
    tts.succeed(request_id)
    assert pipeline.is_quiescent()
    assert changes[-1] is True

    other, other_tts, other_queue = make_pipeline(ahead_chunks=1)
    begin(other, "B")
    stream_sentences(other, 1, "B")
    other_tts.succeed(request_ids(other_tts)[0])
    assert len(other_queue.enqueued) == 1
    other.shutdown()

    assert len(other_queue.enqueued) == 0
    assert other.is_quiescent()


def test_completed_history_does_not_block_pipeline_quiescence(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=1)
    begin(pipeline)
    stream_sentences(pipeline, 1)
    tts.succeed(request_ids(tts)[0])
    queue.finish()

    assert pipeline.interaction_status("A") is SpeechInteractionStatus.COMPLETED
    assert pipeline.chunks_for_interaction("A")
    observations: list[bool] = []
    pipeline.quiescence_changed.connect(
        lambda: observations.append(pipeline.is_quiescent())
    )
    pipeline.shutdown()
    assert pipeline.is_quiescent()
    assert observations == [True]
    assert not pipeline.begin_interaction(
        "late",
        reference_audio=Path("voice-late.wav"),
    )


def test_raw_delta_chunks_and_final_text_is_not_fed_twice(qapp: QApplication) -> None:
    pipeline, tts, _queue = make_pipeline()
    begin(pipeline)
    pipeline.feed_delta("A", SENTENCES[0][:-1])
    pipeline.feed_delta("A", SENTENCES[0][-1])
    pipeline.finish_interaction("A", SENTENCES[0])

    assert [request["text"] for request in tts.requests] == [SENTENCES[0]]
    chunks = pipeline.chunks_for_interaction("A")
    assert "".join(chunk.raw_text for chunk in chunks) == SENTENCES[0]
    assert len(chunks) == 1


def test_delta_partition_does_not_change_pipeline_chunks(qapp: QApplication) -> None:
    text = "".join(SENTENCES[:2])
    first, _tts1, _queue1 = make_pipeline()
    begin(first, "whole")
    first.feed_delta("whole", text)
    first.finish_interaction("whole", text)

    second, _tts2, _queue2 = make_pipeline()
    begin(second, "parts")
    for character in text:
        second.feed_delta("parts", character)
    second.finish_interaction("parts", text)

    assert [chunk.raw_text for chunk in first.chunks_for_interaction("whole")] == [
        chunk.raw_text for chunk in second.chunks_for_interaction("parts")
    ]


def test_finish_flushes_remainder_once_and_error_does_not_flush(
    qapp: QApplication,
) -> None:
    pipeline, tts, _queue = make_pipeline()
    begin(pipeline)
    pipeline.feed_delta("A", "まだ句点のない十分に長い途中の文章")
    pipeline.finish_interaction("A", "まだ句点のない十分に長い途中の文章")
    pipeline.finish_interaction("A", "まだ句点のない十分に長い途中の文章")
    assert len(tts.requests) == 1

    pipeline2, tts2, _queue2 = make_pipeline()
    begin(pipeline2, "B")
    pipeline2.feed_delta("B", "エラー前に残っている十分に長い途中の文章")
    pipeline2.abort_interaction("B")
    pipeline2.finish_interaction("B", "エラー前に残っている十分に長い途中の文章")
    assert tts2.requests == []


def test_request_correlation_exists_before_synchronous_failure_and_reentry(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline()
    failures = []
    pipeline.speech_failed.connect(failures.append)
    begin(pipeline)
    tts.sync_failure = TtsFailure("ignored", "sync_failure", "synchronous")

    pipeline.feed_delta("A", SENTENCES[0] + "次の")

    assert len(failures) == 1
    assert failures[0].interaction_id == "A"
    assert failures[0].chunk_index == 0
    assert pipeline.interaction_status("A") is SpeechInteractionStatus.FAILED
    assert queue.clear_calls == 0
    assert queue.cancel_calls == []


def test_generate_callback_reentrancy_preserves_request_and_chunk_ownership(
    qapp: QApplication,
) -> None:
    pipeline, tts, _queue = make_pipeline()
    begin(pipeline)
    observed = []

    def inspect_during_generate(request_id: str) -> None:
        chunks = pipeline.chunks_for_interaction("A")
        observed.append((chunks[0].request_id, chunks[0].status))

    tts.on_generate = inspect_during_generate
    pipeline.feed_delta("A", SENTENCES[0] + "次の")

    assert observed == [(request_ids(tts)[0], SpeechChunkStatus.GENERATING)]


def test_ready_results_are_enqueued_only_in_chunk_order(qapp: QApplication) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=3)
    begin(pipeline)
    stream_sentences(pipeline, 3)
    ids = request_ids(tts)

    tts.succeed(ids[0])
    tts.succeed(ids[2])
    assert [item.path.name for item in queue.enqueued] == [f"{ids[0]}.wav"]

    tts.succeed(ids[1])
    assert [item.path.name for item in queue.enqueued] == [
        f"{ids[0]}.wav",
        f"{ids[1]}.wav",
        f"{ids[2]}.wav",
    ]


def test_ahead_limit_waits_for_playback_terminal_before_refill(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=2)
    begin(pipeline)
    stream_sentences(pipeline, 4)
    assert len(tts.requests) == 2

    first_id = request_ids(tts)[0]
    tts.succeed(first_id)
    assert len(tts.requests) == 2
    queue.finish()
    assert len(tts.requests) == 3


def test_backlog_chunk_and_char_limits_fail_without_refill(
    qapp: QApplication,
) -> None:
    pipeline, tts, _queue = make_pipeline(ahead_chunks=1, backlog_chunks=1)
    begin(pipeline)
    pipeline.feed_delta("A", "".join(SENTENCES[:3]) + "次の")
    assert len(tts.requests) == 1
    assert pipeline.interaction_status("A") is SpeechInteractionStatus.FAILED

    pipeline2, tts2, _queue2 = make_pipeline(ahead_chunks=1, backlog_chars=10)
    begin(pipeline2, "B")
    pipeline2.feed_delta("B", "".join(SENTENCES[:2]) + "次の")
    assert len(tts2.requests) == 1
    assert pipeline2.interaction_status("B") is SpeechInteractionStatus.FAILED


def test_interaction_char_and_chunk_limits_stop_speech(qapp: QApplication) -> None:
    pipeline, tts, _queue = make_pipeline(interaction_chars=10)
    begin(pipeline)
    pipeline.feed_delta("A", "これは上限より長いraw deltaです。")
    assert tts.requests == []
    assert pipeline.interaction_status("A") is SpeechInteractionStatus.FAILED

    pipeline2, _tts2, _queue2 = make_pipeline(
        ahead_chunks=10, interaction_chunks=1
    )
    begin(pipeline2, "B")
    pipeline2.feed_delta("B", "".join(SENTENCES[:2]) + "次の")
    assert pipeline2.interaction_status("B") is SpeechInteractionStatus.FAILED


def test_tts_failure_cancels_pending_discards_ready_and_keeps_text_independent(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=3)
    failures = []
    pipeline.speech_failed.connect(failures.append)
    begin(pipeline)
    stream_sentences(pipeline, 3)
    ids = request_ids(tts)
    tts.succeed(ids[0])
    tts.succeed(ids[2])
    tts.fail(ids[1])

    assert pipeline.interaction_status("A") is SpeechInteractionStatus.FAILED
    assert len(failures) == 1
    assert queue.clear_calls == 0
    assert len(queue.cancel_calls) == 1
    assert (ids[2], f"reservation-{ids[2]}") in tts.discarded


def test_playback_failure_stops_remaining_speech_and_releases_outputs(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=2)
    begin(pipeline)
    stream_sentences(pipeline, 2)
    for request_id in request_ids(tts):
        tts.succeed(request_id)

    queue.finish(outcome="failed")

    assert pipeline.interaction_status("A") is SpeechInteractionStatus.FAILED
    assert len(tts.released) == 2


def test_old_playback_failure_and_release_do_not_change_new_interaction(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=1)
    failures = []

    def begin_new_interaction_on_failure(failure: object) -> None:
        failures.append(failure)
        begin(pipeline, "B")
        stream_sentences(pipeline, 1, "B")
        tts.succeed(request_ids(tts)[-1])

    pipeline.speech_failed.connect(begin_new_interaction_on_failure)
    begin(pipeline, "A")
    stream_sentences(pipeline, 1, "A")
    old_request_id = request_ids(tts)[0]
    tts.succeed(old_request_id)
    old_item = queue.enqueued[0]

    queue.item_terminal.emit(
        PlaybackQueueTerminal(
            old_item,
            f"play-{old_item.item_id}",
            "failed",
            "old playback failed",
        )
    )
    assert pipeline.interaction_status("A") is SpeechInteractionStatus.FAILED
    assert len(failures) == 1
    assert pipeline.interaction_status("B") is SpeechInteractionStatus.ACTIVE
    assert len(queue.enqueued) == 1
    new_item = queue.enqueued[0]

    queue.item_released.emit(
        PlaybackQueueReleased(old_item, f"play-{old_item.item_id}")
    )

    assert pipeline.interaction_status("B") is SpeechInteractionStatus.ACTIVE
    assert len(failures) == 1
    assert queue.enqueued == [new_item]
    assert tts.released.count(old_item.path) == 1

    queue.finish()
    assert pipeline.interaction_status("B") is SpeechInteractionStatus.COMPLETED


def test_new_interaction_isolates_late_old_success_and_failure(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline()
    begin(pipeline, "A")
    pipeline.feed_delta("A", SENTENCES[0] + "次の")
    old_id = request_ids(tts)[0]
    begin(pipeline, "B")
    pipeline.feed_delta("B", SENTENCES[1] + "次の")
    new_id = request_ids(tts)[1]

    tts.succeed(old_id)
    tts.fail(old_id)
    assert queue.enqueued == []
    assert pipeline.interaction_status("B") is SpeechInteractionStatus.ACTIVE
    assert (old_id, f"reservation-{old_id}") in tts.discarded

    tts.succeed(new_id)
    assert len(queue.enqueued) == 1


def test_cancelled_or_failed_interaction_never_refills_or_revives_on_finish(
    qapp: QApplication,
) -> None:
    pipeline, tts, _queue = make_pipeline(ahead_chunks=1)
    begin(pipeline)
    text = "".join(SENTENCES[:3])
    pipeline.feed_delta("A", text)
    first_id = request_ids(tts)[0]
    pipeline.cancel_interaction("A")
    pipeline.feed_delta("A", "late")
    pipeline.finish_interaction("A", text + "late")
    tts.succeed(first_id)

    assert len(tts.requests) == 1
    assert pipeline.interaction_status("A") is SpeechInteractionStatus.CANCELLED


def test_voice_is_snapshotted_per_interaction(qapp: QApplication) -> None:
    pipeline, tts, _queue = make_pipeline()
    settings = {"seed": 1, "nested": {"speed": 2}}
    pipeline.begin_interaction(
        "A", reference_audio="voice-a.wav", settings=settings
    )
    settings["seed"] = 99
    settings["nested"]["speed"] = 88
    pipeline.feed_delta("A", SENTENCES[0] + "次の")
    assert tts.requests[0]["reference_audio"] == Path("voice-a.wav").resolve()
    assert tts.requests[0]["settings"] == {"seed": 1, "nested": {"speed": 2}}

    pipeline.begin_interaction(
        "B", reference_audio="voice-b.wav", settings={"seed": 2}
    )
    pipeline.feed_delta("B", SENTENCES[1] + "次の")
    assert tts.requests[-1]["reference_audio"] == Path("voice-b.wav").resolve()
    assert tts.requests[-1]["settings"] == {"seed": 2}


def test_chunk_wav_correlation_survives_playback_and_cleanup_is_delegated(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline()
    begin(pipeline)
    stream_sentences(pipeline, 1)
    request_id = request_ids(tts)[0]
    result = tts.succeed(request_id)
    queue.start()
    queue.finish()

    snapshot = pipeline.chunks_for_interaction("A")[0]
    assert snapshot.interaction_id == "A"
    assert snapshot.chunk_index == 0
    assert snapshot.request_id == request_id
    assert snapshot.output_path == result.output_path.resolve()
    assert snapshot.reservation_key == result.reservation_key
    assert snapshot.status is SpeechChunkStatus.CONSUMED
    assert tts.released == [result.output_path.resolve()]
    assert pipeline.interaction_status("A") is SpeechInteractionStatus.COMPLETED


def test_unknown_success_is_discarded_by_exact_reservation_identity(
    qapp: QApplication,
) -> None:
    _pipeline, tts, queue = make_pipeline()
    tts.generation_succeeded.emit(
        TtsGenerationResult("unknown", Path("unknown.wav"), 1, 0.1, "unknown-key")
    )
    assert tts.discarded == [("unknown", "unknown-key")]
    assert queue.enqueued == []


def test_registered_active_success_while_closing_is_correlated_and_discarded(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=1)
    begin(pipeline)
    stream_sentences(pipeline, 2)
    request_id = request_ids(tts)[0]
    tts.active_id = request_id

    tts.shutdown()
    result = tts.succeed(request_id)
    pipeline.feed_delta("A", "終了後のlate delta")
    pipeline.finish_interaction("A", "終了後のlate final")

    chunks = pipeline.chunks_for_interaction("A")
    assert pipeline.interaction_status("A") is SpeechInteractionStatus.CANCELLED
    assert chunks[0].request_id == request_id
    assert chunks[0].reservation_key == result.reservation_key
    assert chunks[0].status is SpeechChunkStatus.DISCARDED
    assert chunks[1].status is SpeechChunkStatus.CANCELLED
    assert tts.referenced == []
    assert tts.discarded == [(request_id, result.reservation_key)]
    assert queue.enqueued == []
    assert len(tts.requests) == 1
