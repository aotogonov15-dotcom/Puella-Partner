"""Fixture for the S46 mock paid GUI and registered voice handoff."""

from collections import deque

from app.normal.audio import AudioPipeline
from app.s1.model import digest
from scripts import s31_structured_sub_trial as s31


MAX_CLIPS_PER_TURN = 2
MAX_CLIPS = 6
MAX_CLIP_BYTES = 240


class VoiceRehearsal(s31.Trial):
    """The normal owners run with injected mock HTTP, Native and player."""

    def __init__(self, window, fixture, *, player_factory):
        plan, *_ = fixture
        pinned, _ = s31.load_plan(s31.PRODUCT_SEQUENCE_PLAN)
        runtime = window.controller.runtime
        s31.require(plan == pinned and runtime._backend_factory is not None
                    and runtime._registry_factory is not None, "s46_mock_fixture")
        self.player_factory = player_factory
        self.held = None
        self.allowed = deque()
        self.released_turn = 0
        super().__init__(window, fixture, rehearsal=True)

    def _install_audio(self):
        c = self.controller
        s31.require(c.configure_audio_backend("managed-irodori"), "s46_registered_audio")
        self.voice_revision = c.audio.synthesizer_revision
        c.audio.player_factory = self.player_factory
        self._complete_speech = c.audio.complete_speech
        c.audio.complete_speech = self._hold_speech

    def _voice_bound(self):
        c = self.controller
        return c.audio_backend == "managed-irodori" and c.audio.synthesizer_revision == self.voice_revision

    def _hold_speech(self, generation, speech):
        c = self.controller
        operation = c.audio._operation(generation)
        active = c.active
        if (self.failed or self.held is not None or self.pending is None
                or active is None or active.request is not self.pending[0]
                or active.request.generation != generation or operation is None or operation.finished):
            self.failed = self.failed or "s46_stale_final"
            c.audio.cancel()
            return
        self.held = generation, speech, operation, active.initial.turn_id

    def _verified_speech(self, semantic_ok):
        c = self.controller
        pending, held = self.pending, self.held
        n = self.attempted
        s31.require(not self.failed and pending is not None and held is not None
                    and self.released_turn == n - 1 and semantic_ok is True, "s46_review_required")
        request, context_hash, audio_offset, _ = pending
        generation, speech, operation, accepted_turn = held
        step = self.steps[n - 1]
        s31.require(c.api_access_state == "closed" and c.idle_boundary() and not c._jobs
                    and not c.audio_cleanup_unconfirmed and not c.closing and self._selection(step)
                    and c.audio_ready and self._voice_bound() and generation == request.generation
                    and c.audio._operation(generation) is operation and not operation.finished
                    and self.clock() < self.started + self.limits["close_start_seconds"], "s46_settlement")
        s31.require(self.key_reads == self.dispatch_count == n and self.dispatch is not None
                    and self.dispatch.closed and self.dispatch._requests == 1
                    and self.document_format == "PASS" and self.provider_model_matches is True, "s46_provider")
        rows = s31.db_rows(self.target)
        s31.require(len(rows) == n and rows[:-1] == self.rows, "s46_db_scope")
        conv, turn, status, user, reply, persona_hash, persisted_hash = rows[-1]
        s31.require((conv, turn, status, user, persona_hash, persisted_hash)
                    == (request.conversation_id, accepted_turn, "SUCCEEDED", request.user,
                        digest(request.persona), context_hash)
                    and c.snapshot.turns and c.snapshot.turns[-1].id == accepted_turn
                    and type(reply) is str and digest(reply) == self.canonical_reply
                    and len(reply.encode("utf-8")) <= self.limits["completed_reply_bytes"], "s46_canonical_reply")
        history = "\n\n".join(f"あなた [保存済み]\n{row[3]}\n\nキャラクター\n{row[4]}"
                              for row in rows if row[0] == conv)
        s31.require(self.window.history.toPlainText() == history, "s46_gui_reply")
        self._usage({}, request, status, settle=False)
        roles = s31.rendered_roles(reply)
        dialogue = roles[0]
        s31.require(tuple(dialogue) == speech
                    and self.typed_speech == [digest(text) for text in speech], "s46_typed_speech")
        s31.check_quality(reply, roles, step)
        if "choose" in step:
            s31.speech_choice(reply, dialogue, step["choose"])
        if step.get("recall_choice"):
            options = self.steps[0]["choose"]
            first = self.rows[0][4]
            expected = s31.speech_choice(first, s31.rendered_roles(first)[0], options)
            s31.require(s31.speech_choice(reply, dialogue, options) == expected, "main_choice_not_recalled")
        chunks = tuple(chunk for part in speech for chunk in AudioPipeline._speech_chunks(part))
        s31.require(0 < len(chunks) <= MAX_CLIPS_PER_TURN and len(chunks) + audio_offset <= MAX_CLIPS
                    and all(len(chunk.encode("utf-8")) <= MAX_CLIP_BYTES for chunk in chunks), "s46_speech_cap")
        s31.require(not self.allowed and len(self.generated) == len(self.released) == audio_offset, "s46_audio_return")
        return conv, turn, generation, speech, chunks

    def release_after_review(self, *, semantic_ok):
        """Record a one-use mock admission before handing speech to the normal queue."""
        try:
            conv, turn, generation, speech, chunks = self._verified_speech(semantic_ok)
            s31.publish(self.evidence / f"{self.attempted}-speech-release.json", dict(
                execution=self.execution, conversation_id=conv, turn_id=turn, generation=generation,
                reply_sha256=self.canonical_reply, chunk_sha256=[digest(part) for part in chunks],
                chunk_bytes=[len(part.encode("utf-8")) for part in chunks]))
            s31.require(not self.failed and self.controller.audio._operation(generation) is self.held[2]
                        and self.clock() < self.started + self.limits["close_start_seconds"],
                        "s46_release_boundary")
            with self.lock:
                self.allowed.extend(chunks)
            self.held = None
            self.released_turn = self.attempted
            self._complete_speech(generation, speech)
        except Exception as error:
            self.failed = self.failed or (str(error) if type(error) is s31.TrialError else "s46_release_unknown")
            self.held = None
            with self.lock:
                self.allowed.clear()
            self.controller.audio.cancel()
            raise s31.TrialError(self.failed) from None

    def consume_mock_clip(self, text):
        with self.lock:
            if (self.failed or not self.allowed or self.allowed[0] != text
                    or self.clock() >= self.started + self.limits["close_start_seconds"]):
                self.failed = self.failed or "s46_clip_scope"
                self.allowed.clear()
                raise s31.TrialError(self.failed)
            self.allowed.popleft()
            self.generated.append(text)

    def assess(self, *, semantic_ok):
        s31.require(self.attempted > 0 and self.released_turn == self.attempted and not self.allowed,
                    "s46_audio_pending")
        return super().assess(semantic_ok=semantic_ok)
