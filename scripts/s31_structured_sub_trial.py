"""Bounded structured conversation acceptance using S31's normal GUI verifier."""
from contextlib import ExitStack, closing
from dataclasses import asdict
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from threading import Lock
from time import monotonic
from unittest.mock import patch

from app.llm.http_client import _body
from app.llm.responses import LLMFailure, build_payload
from app.llm.structured_reply import GUIDANCE
from app.models.character_profile import CharacterProfile
from app.models.llm_settings import LLMSettings
from app.normal.audio import FakeSynthesizer, _QtPlayer
from app.normal.catalog import Catalog
from app.normal.metering import UsageCollector
from app.normal.runtime import NormalTransport
from app.normal.session_runtime import SessionRuntime
from app.normal.settings import AppSettings, Preferences
from app.normal.storage import NormalStore, NormalTarget
from app.s1.model import MAX_TEXT_BYTES, digest
from app.services.store_exclusive import canonical_database_path
from app.services.streaming_text_chunker import StreamingTextChunker


REPO = Path(__file__).resolve().parents[1]
PLAN = REPO / "docs" / "s31-structured-sub-plan.json"
SEQUENCE_PLAN = REPO / "docs" / "s31-structured-sequence-plan.json"
PRODUCT_SEQUENCE_PLAN = REPO / "docs" / "s31-structured-product-sequence-plan.json"
REVISION = "s31-structured-sub-fake"
FORMAT = re.compile(r"「([^「」『』]+)」|『([^「」『』]+)』|([^「」『』]+)")


class TrialError(RuntimeError):
    """A body-free stop reason."""


def require(condition, code):
    if not condition:
        raise TrialError(code)


def publish(path, record):
    raw = (json.dumps(record, ensure_ascii=True, sort_keys=True) + "\n").encode("ascii")
    with path.open("xb") as output:
        output.write(raw)
        output.flush()
        os.fsync(output.fileno())
    require(path.read_bytes() == raw, "evidence_readback")


def load_plan(plan_path=PLAN):
    require(plan_path in (PLAN, SEQUENCE_PLAN, PRODUCT_SEQUENCE_PLAN), "fixed_plan_path")
    raw = plan_path.read_bytes()
    plan = json.loads(raw)
    limits = plan["limits"]
    price = plan["pricing"]
    settings = plan["settings"]
    sequence = plan_path != PLAN
    steps = plan["steps"] if sequence else [plan["step"]]
    scope = [("MAIN", 0), ("SUB", 0), ("MAIN", 1)] if sequence else [("SUB", 0)]
    estimate = ((limits["planning_input_tokens_per_post"] * Decimal(price["input_usd_per_million"])
                 + settings["max_output_tokens"] * Decimal(price["output_usd_per_million"]))
                * len(scope)) / 1_000_000
    require((limits["post"], limits["credential_reads"], limits["retry"], settings["max_output_tokens"])
            == (len(scope), len(scope), 0, 512)
            and [(step["role"], step["pairs"]) for step in steps] == scope
            and plan["endpoint"] == "https://api.openai.com/v1/responses"
            and settings["model"] == "gpt-5.4-mini-2026-03-17"
            and estimate == Decimal(price["planning_total_usd"]) < Decimal(price["operator_ceiling_usd"])
            == Decimal("0.05"), "fixed_plan")
    return plan, sha256(raw).hexdigest()


def app_settings(plan):
    return AppSettings(LLMSettings(**plan["settings"]), plan["limits"]["post"], structured_reply=True)


def seed(root, *, expected_plan_hash=None, plan_path=PLAN):
    """Create a fresh isolated data root with zero turns; consume no API slot."""
    plan, plan_hash = load_plan(plan_path)
    require(expected_plan_hash is None or expected_plan_hash == plan_hash, "fixed_plan")
    root = Path(root).absolute()
    require(root.parent.resolve() == root.parent and root.parent.is_dir(), "fixture_parent")
    root.mkdir(exist_ok=False)
    (root / "evidence").mkdir()
    return _seed_fixture(plan, plan_hash, root, root / "PuellaPartner")


def _seed_fixture(plan, plan_hash, root, target_dir):
    """Seed a fresh chat target after the caller reserves the root and evidence."""
    root = Path(root).absolute()
    evidence = root / "evidence"
    target_dir = root / target_dir
    require(target_dir.parent == root and target_dir != evidence, "fixture_target")
    require(evidence.is_dir() and canonical_database_path(evidence) == evidence, "fixture_evidence")
    receipt = evidence / "fixture.json"
    require(not receipt.exists() and not receipt.is_symlink(), "fixture_receipt_exists")
    target = NormalTarget.prepare(target_dir, create=True)
    settings = app_settings(plan)
    Preferences(target.root).save(settings)
    profile = CharacterProfile(**plan["profile"])
    catalog = Catalog(target.root / "characters")
    catalog.save(profile)
    store = NormalStore(target, characters=catalog.characters)
    main = plan["conversations"]["MAIN"]
    sub = plan["conversations"].get("SUB")
    try:
        store.open()
        require(store.create_main(profile.character_id, main["title"], main["id"]).outcome
                == "committed", "fixture_main")
        if sub is not None:
            require(store.create_sub(profile.character_id, sub["title"], sub["id"]).outcome
                    == "committed", "fixture_sub")
        added = store.save_memory(profile.character_id, title=plan["note"]["title"],
                                  body=plan["note"]["body"], conversation_id=main["id"])
        require(added.outcome == "committed" and added.note is not None, "fixture_note")
        first = main if "steps" in plan else sub
        require(store.snapshot(first["id"]).selected == first["id"], "fixture_selection")
        require(not store.connection.execute("SELECT 1 FROM turns").fetchone(), "fixture_nonempty")
    finally:
        require(store.close(), "fixture_close")
    note = added.note
    note_item = dict(kind="user_note", id=note.id, revision=note.revision,
                     updated_at_us=note.updated_at_us, title=note.title, text=note.body)
    target = NormalTarget.prepare(target.root)
    record = dict(plan_sha256=plan_hash, store_id=target.store_id,
                  profile_sha256=digest(profile.to_persistent_dict()),
                  note_sha256=digest(note_item), settings_sha256=digest(settings.record()),
                  main_id=main["id"], turn_count=0)
    if sub is not None:
        record["sub_id"] = sub["id"]
    publish(receipt, record)
    return plan, target, evidence, note_item


def rendered_roles(text):
    """Read role delimiters reserved by the product renderer, without audio extraction."""
    end = 0
    dialogue, references, descriptions = [], [], []
    for match in FORMAT.finditer(text):
        require(match.start() == end, "rendered_format")
        end = match.end()
        speech, quote, prose = match.groups()
        if speech is not None:
            require(bool(speech.strip()), "rendered_format")
            dialogue.append(speech)
        elif quote is not None:
            references.append(quote)
        else:
            descriptions.append(prose)
    require(end == len(text) and end > 0, "rendered_format")
    return dialogue, references, descriptions


def check_quality(text, roles, step):
    dialogue, references, descriptions = roles
    quote = step.get("reference")
    require(len(dialogue) >= step.get("minimum_speech", 1), "missing_own_speech")
    require(references == ([quote] if quote else []) and (not quote or text.count(quote) == 1),
            "quote_role_or_duplication")
    if cue := step.get("exclusive_quote_cue"):
        outside_quote = "".join(match.group(1) or match.group(3) or "" for match in FORMAT.finditer(text))
        require(cue not in outside_quote, "quote_role_or_duplication")
    if step.get("require_description", True):
        require(any(char.isalpha() for prose in descriptions for char in prose), "missing_description")
    if step.get("minimum_speech", 1) > 1:
        speech_matches = [match for match in FORMAT.finditer(text) if match.group(1) is not None]
        require(any(any(char.isalpha() for char in text[left.end():right.start()])
                    for left, right in zip(speech_matches, speech_matches[1:])), "description_position")
    require(all(any(fact in part for part in dialogue) for fact in step["regular_speech"]),
            "speech_facts_or_style")
    require(not any(word in text for word in step.get("absent", [])), "scope_reply")


def speech_chunks(dialogue):
    chunks = []
    for line in dialogue:
        chunker = StreamingTextChunker(min_chars=1)
        chunks.extend(chunk.speech_text for chunk in chunker.feed(line) + chunker.finish()
                      if chunk.is_speakable and chunk.speech_text)
    return chunks


def speech_choice(text, dialogue, options):
    choices = [choice for choice in options if any(choice in line for line in dialogue)]
    require(len(choices) == 1 and all(choice not in text for choice in options if choice not in choices),
            "ambiguous_choice")
    return choices[0]


def db_rows(target):
    with closing(sqlite3.connect(target.database.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        return db.execute(
            "SELECT conversation_id,turn_id,status,user_text,assistant_text,persona_sha256,context_sha256 "
            "FROM turns ORDER BY accepted_at_us,turn_id").fetchall()


class Trial:
    """One window, a single active arm and body-free receipts."""

    # Paid trials can opt in to both a fixed wire tier and its provider confirmation.
    _required_service_tier = None
    _audio_report_prefix = "fake"
    _expected_speech_chunks = staticmethod(speech_chunks)

    def __init__(self, window, fixture, *, rehearsal=False, clock=monotonic):
        self.plan, self.target, self.evidence, self.note = fixture
        self.window, self.controller, self.clock = window, window.controller, clock
        require(type(rehearsal) is bool and (rehearsal or self.target.root.parent
                == PLAN.parents[1] / self.plan["output_root"]), "trial_output_root")
        self.execution = "synthetic_http" if rehearsal else "operator_run"
        self.steps = self.plan["steps"] if "steps" in self.plan else [self.plan["step"]]
        self.limits = self.plan["limits"]
        self.profile = CharacterProfile(**self.plan["profile"])
        self.settings = app_settings(self.plan)
        self.rows, self.generated = [], []
        self.results = []
        self.estimated_uncached = Decimal(0)
        self.played, self.completed, self.released = [], [], []
        self.lock = Lock()
        self.started = clock()
        self.armed = self.pending = self.failed = self.canonical_reply = self.typed_speech = None
        self.dispatch = self.body_binding = self.provider_model_matches = self.result = None
        self._required_wire_body = self.provider_tier_matches = None
        self.document_format = "NOT_EVALUATED"
        self.key_reads = 0
        self.dispatch_count = 0
        self.attempted = 0
        c = self.controller
        require(c.mode == "openai" and c.api_access_state == "closed" and c.idle_boundary()
                and c.storage.target == self.target and not db_rows(self.target)
                and not c.usage_ledger.records and c.session_requests_used == 0 and not c.audio.enabled,
                "fresh_closed_window")
        prepare = c.request_preparer
        generate = c.generation_factory
        final = c._generation_final
        self._install_audio()

        def prepare_once(request):
            try:
                return self._admit(prepare(request))
            except Exception as error:
                self.failed = self.failed or (
                    str(error) if type(error) is TrialError else "request_preparation_unknown")
                self.armed = None
                raise TrialError(self.failed) from None

        c.request_preparer = prepare_once

        def generate_once(request):
            if (self.failed or self.pending is None or request is not self.pending[0]
                    or c.session_requests_used != self.attempted - 1
                    or not self._input_active(self.pending[3])
                    or self.clock() + self.settings.llm.total_timeout_seconds
                    >= self.started + self.limits["close_start_seconds"]):
                self.failed = self.failed or "generation_boundary"
                raise TrialError(self.failed)
            return generate(request)

        c.generation_factory = generate_once

        def capture_final(event):
            active = c.active
            if (self.pending is not None and active is not None
                    and active.request is self.pending[0] and active.terminal is None
                    and type(event.text) is str and type(event.speech) is tuple):
                self.canonical_reply = digest(event.text)
                self.typed_speech = [digest(text) for text in event.speech]
            return final(event)

        c._generation_final = capture_final

    @property
    def step(self):
        return self.steps[min(self.attempted, len(self.steps) - 1)]

    def _install_audio(self):
        audio = self.controller.audio
        require(audio.configure_synthesizer(self._fake, REVISION), "fixture_fake_audio")
        audio.player_factory = self._player_factory()

    def _voice_bound(self):
        return self.controller.audio.synthesizer_revision == REVISION

    def instrument(self, stack):
        """Count and bind the native boundaries without replacing their owners."""
        from app.llm import generation
        from app.normal import controller

        runtime = self.controller.runtime
        require(type(runtime) is SessionRuntime, "trial_runtime")
        factory = runtime._registry_factory
        project = generation.project_reply
        if self.execution == "synthetic_http":
            require(factory is not None and runtime._backend_factory is not None, "rehearsal_requires_mock_io")
        trial = self
        required_tier = self._required_service_tier

        def registry():
            if factory is None:
                import winreg
                inner = winreg
            else:
                inner = factory()

            class CountedRegistry:
                HKEY_CURRENT_USER = inner.HKEY_CURRENT_USER
                KEY_QUERY_VALUE = inner.KEY_QUERY_VALUE
                REG_SZ = inner.REG_SZ
                OpenKey = staticmethod(inner.OpenKey)
                CloseKey = staticmethod(inner.CloseKey)

                @staticmethod
                def QueryValueEx(handle, name):
                    n = trial.attempted
                    require(name == "OPENAI_API_KEY" and trial.key_reads == trial.dispatch_count == n - 1
                            and trial.dispatch is None and trial._send_window(), "credential_boundary")
                    publish(trial.evidence / f"{n}-key-read-attempt.json", dict(
                        ordinal=n, execution=trial.execution, source="HKCU Environment"))
                    require(trial._send_window(), "credential_boundary")
                    trial.key_reads += 1
                    return inner.QueryValueEx(handle, name)

            return CountedRegistry

        class CountedTransport(NormalTransport):
            def handle_request(self, request):
                n = trial.attempted
                require(trial.key_reads == n and trial.dispatch_count == n - 1
                        and trial.dispatch is None and trial._send_window()
                        and request.method == "POST" and str(request.url) == trial.plan["endpoint"],
                        "wire_boundary")
                body = request.content
                actual = (len(body), sha256(body).hexdigest())
                require(actual == trial.body_binding
                        and (required_tier is None or body == trial._required_wire_body),
                        "wire_body_mismatch")
                publish(trial.evidence / f"{n}-post-dispatch.json",
                        dict(ordinal=n, body_bytes=actual[0], body_sha256=actual[1]))
                require(trial._send_window(), "wire_boundary")
                trial.dispatch = self
                trial.dispatch_count += 1
                trial._required_wire_body = None
                return super().handle_request(request)

        class ObservedUsage(UsageCollector):
            def observe(self, event):
                super().observe(event)
                if type(event) is dict and event.get("type") == "response.completed":
                    response = event.get("response")
                    if required_tier is not None:
                        trial.provider_tier_matches = (type(response) is dict
                                                       and response.get("service_tier") == required_tier)
                    if type(response) is dict and type(response.get("model")) is str:
                        trial.provider_model_matches = response["model"] == trial.settings.llm.model

        def observe_document(canonical, **kwargs):
            try:
                reply = project(canonical, **kwargs)
            except LLMFailure:
                trial.document_format = "FAIL"
                raise
            trial.document_format = "PASS"
            return reply

        stack.enter_context(patch.object(runtime, "_registry_factory", registry))
        stack.enter_context(patch.object(controller, "NormalTransport", CountedTransport))
        stack.enter_context(patch.object(controller, "UsageCollector", ObservedUsage))
        stack.enter_context(patch.object(generation, "project_reply", observe_document))
        if required_tier is not None:
            class TierBoundClient(controller.OwnedClient):
                def create(self, **payload):
                    return super().create(**payload, service_tier=required_tier)

            stack.enter_context(patch.object(controller, "OwnedClient", TierBoundClient))

    def _send_window(self):
        return (not self.failed and 0 < self.attempted <= self.limits["post"] and self.pending is not None
                and self._input_active(self.pending[3])
                and self.clock() < self.started + self.limits["close_start_seconds"])

    def _fake(self):
        trial = self

        class TraceFake(FakeSynthesizer):
            def generate(self, text, path):
                with trial.lock:
                    trial.generated.append(text)
                super().generate(text, path)

        return TraceFake()

    def _player_factory(self):
        trial = self

        class ObservedPlayer(_QtPlayer):
            def _ensure(self):
                new = self.player is None
                super()._ensure()
                if new:
                    self.player.playback_attempt_started.connect(lambda e: trial.played.append(e.playback_id))
                    self.player.playback_terminal.connect(
                        lambda e: trial.completed.append((e.playback_id, e.outcome)))
                    self.player.source_released.connect(lambda e: trial.released.append(e.playback_id))

        return ObservedPlayer

    def _selection(self, step):
        selected = self.controller.selected_conversation
        spec = self.plan["conversations"][step["role"]]
        return (selected is not None and
                (selected.id, selected.role, selected.title, selected.character_id)
                == (spec["id"], step["role"], spec["title"], self.profile.character_id))

    def arm(self):
        """Arm one fixed send while CLOSED; the ordinary GUI still controls enable and Send."""
        self._arm(self.step["input"], api_access_state="closed")

    def _arm_ready(self, api_access_state):
        c = self.controller
        return (c.mode == "openai" and c.api_access_state == api_access_state and c.idle_boundary()
                and c.preferences == self.settings and c.audio_ready and not c.audio.busy
                and self._voice_bound() and c.memory_enabled
                and not c.memory_auto_search and not c.memory_selected_ids and self._selection(self.step))

    def _arm(self, text, *, api_access_state):
        n = len(self.rows)
        require(not self.failed and self.armed is None and self.pending is None
                and n == self.attempted == len(self.results) < self.limits["post"], "step_sequence")
        require(self._arm_ready(api_access_state) and self.window.editor.toPlainText() == text
                and db_rows(self.target) == self.rows,
                "arm_preflight")
        now = self.clock()
        require(self._can_arm_at(now), "session_deadline")
        self.armed = (now, len(self.generated), text)

    def _can_arm_at(self, now):
        return (now + self.limits["arm_to_send_seconds"] + self.settings.llm.total_timeout_seconds
                < self.started + self.limits["close_start_seconds"])

    def _input_active(self, armed_at):
        return self.clock() < armed_at + self.limits["arm_to_send_seconds"]

    def _admit(self, request):
        require(not self.failed and self.armed is not None and self.pending is None, "unarmed")
        armed_at, offset, text = self.armed
        self.armed = None
        n = self.attempted
        step = self.step
        c = self.controller
        require(self._input_active(armed_at)
                and c.api_access_state == "enabled" and c.session_requests_used == n
                and c.audio_ready and not c.audio.busy and self._voice_bound()
                and c.preferences == self.settings and self._selection(step), "send_preflight")
        conv = self.plan["conversations"][step["role"]]["id"]
        history = tuple((row[3], row[4]) for row in self.rows if row[0] == conv)
        persona = self.profile.build_instructions() + GUIDANCE
        memory = {"type": "character_reference_data", "character_id": self.profile.character_id,
                  "items": [self.note]}
        require((request.provider, request.conversation_id, request.character_id, request.character_name,
                 request.user, request.persona, request.llm_settings, request.max_output_bytes, request.history)
                == ("openai", conv, self.profile.character_id, self.profile.display_name, text,
                    persona, self.settings.llm, MAX_TEXT_BYTES, history)
                and request.structured_reply is True and len(history) == step["pairs"]
                and c.memory_last_counts == (1, 0, 0)
                and json.loads(request.memory_context) == memory, "request_scope")
        payload = build_payload(request)
        if self._required_service_tier is not None:
            payload["service_tier"] = self._required_service_tier
        body = _body(payload, self.settings.llm.read_timeout_seconds, structured_reply=True)
        self.body_binding = len(body), sha256(body).hexdigest()
        require(len(body) <= self.limits["request_body_bytes"], "wire_limit")
        context_hash = digest((request.provider, request.max_output_bytes, asdict(request.llm_settings),
                               history, request.user, request.memory_context, {"structured_reply": True}))
        publish(self.evidence / f"{n + 1}-attempt.json",
                dict(execution=self.execution, generation=request.generation,
                     conversation_id=conv, history_pairs=len(history),
                     context_sha256=context_hash, persona_sha256=digest(persona),
                     body_bytes=self.body_binding[0], body_sha256=self.body_binding[1]))
        self.attempted += 1
        self.pending = (request, context_hash, offset, armed_at)
        self.canonical_reply = self.typed_speech = self.provider_model_matches = self.dispatch = None
        self._required_wire_body = body if self._required_service_tier is not None else None
        self.provider_tier_matches = None
        self.document_format = "NOT_EVALUATED"
        return request

    def assess(self, *, semantic_ok):
        """Call after GUI settles and paid access is CLOSED. A non-PASS ends the run."""
        require(self.pending is not None and not self.failed, "no_pending_attempt")
        request, context_hash, offset, _ = self.pending
        n = self.attempted
        step = self.steps[n - 1]
        report = dict(execution=self.execution, technical="UNKNOWN", format=self.document_format,
                      conversation_quality="NOT_EVALUATED", step=n, role=step["role"])
        c = self.controller
        try:
            require(c.api_access_state == "closed" and c.idle_boundary() and not c._jobs
                    and not c.audio.busy and not c.audio_cleanup_unconfirmed
                    and self.clock() < self.started + self.limits["close_start_seconds"],
                    "settlement_unknown")
            rows = db_rows(self.target)
            require(len(rows) == n and rows[:-1] == self.rows, "db_scope")
            conv, turn_id, state, user, reply, persona_hash, persisted_hash = rows[-1]
            require((conv, user, persona_hash, persisted_hash)
                    == (request.conversation_id, request.user, digest(request.persona), context_hash), "db_scope")
            self.rows = rows
            report.update(turn_id=turn_id, stored_status=state, request_history_pairs=len(request.history),
                          completed_model_matches=self.provider_model_matches)
            if self._required_service_tier is not None:
                report["completed_service_tier_matches"] = self.provider_tier_matches
            with self.lock:
                spoken = self.generated[offset:]
            report[f"{self._audio_report_prefix}_chunks"] = len(spoken)
            played, completed, released = self.played[offset:], self.completed[offset:], self.released[offset:]
            require(self.key_reads == self.dispatch_count == n and self.dispatch is not None and self.dispatch.closed
                    and self.dispatch._requests == 1, "dispatch_unknown")
            if state != "SUCCEEDED":
                require(reply is None and not spoken and not played, "unexpected_failed_reply")
                report.update(provider_code=c.last_error_code, safe_silence=True)
                self._usage(report, request, state)
                raise TrialError("response_rejected")
            require(self.document_format == "PASS", "structured_validation_unknown")
            require(type(reply) is str and digest(reply) == self.canonical_reply, "canonical_reply")
            report["reply_sha256"] = self.canonical_reply
            require(len(reply.encode("utf-8")) <= self.limits["completed_reply_bytes"], "reply_limit")
            try:
                roles = rendered_roles(reply)
            except TrialError:
                report["format"] = "FAIL"
                raise
            report["format"] = "PASS"
            self._usage(report, request, state)
            require(self.provider_model_matches is not None, "provider_model_unknown")
            require(self.provider_model_matches, "provider_model_mismatch")
            if self._required_service_tier is not None:
                require(self.provider_tier_matches is True, "provider_service_tier_mismatch")
            expected_history = "\n\n".join(
                f"あなた [保存済み]\n{row[3]}\n\nキャラクター\n{row[4]}" for row in rows if row[0] == conv)
            require(self._selection(step) and self.window.history.toPlainText() == expected_history, "gui_reply")
            report["gui_canonical_sqlite_match"] = True
            dialogue, quotes, descriptions = roles
            report["role_counts"] = dict(speech=len(dialogue), quote=len(quotes), narration_runs=len(descriptions))
            require(self.typed_speech == [digest(text) for text in dialogue]
                    and spoken == self._expected_speech_chunks(dialogue) and c.audio_ready, "audio_order")
            require(len(played) == len(spoken) and played == released
                    and completed == [(playback, "completed") for playback in played], "playback_return")
            require(not list(self.target.root.glob("audio/**/*.wav")), "wav_return")
            report.update(technical="PASS", speech_sha256=[digest(text) for text in spoken])
            report[f"{self._audio_report_prefix}_completed_and_released"] = len(completed)
            try:
                self._check_quality(reply, roles, step)
                if "choose" in step:
                    speech_choice(reply, dialogue, step["choose"])
                if step.get("recall_choice"):
                    options = self.steps[0]["choose"]
                    first = self.rows[0][4]
                    first_choice = speech_choice(first, rendered_roles(first)[0], options)
                    require(speech_choice(reply, dialogue, options) == first_choice, "main_choice_not_recalled")
                    report["previous_main_choice_recalled"] = True
                require(semantic_ok is not None, "semantic_review_unknown")
                require(semantic_ok is True, "semantic_review")
            except TrialError as error:
                report["conversation_quality"] = "UNKNOWN" if str(error).endswith("_unknown") else "FAIL"
                raise
            report.update(outcome="PASS", conversation_quality="PASS")
        except Exception as exc:
            self.failed = str(exc) if type(exc) is TrialError else "assessment_unknown"
            outcome = "UNKNOWN" if self.failed.endswith("_unknown") else "FAIL"
            if report["technical"] != "PASS":
                report["technical"] = outcome
            report.update(outcome=outcome, code=self.failed)
        try:
            publish(self.evidence / f"{n}-result.json", report)
        except Exception:
            self.failed = "evidence_unknown"
            raise TrialError(self.failed) from None
        self.pending = None
        self._required_wire_body = None
        self.result = report
        self.results.append(report)
        return report

    def _check_quality(self, reply, roles, step):
        check_quality(reply, roles, step)

    def _remaining_budget_allows(self, prospective_cost, remaining):
        price = self.plan["pricing"]
        reserve = remaining * Decimal(price["planning_total_usd"]) / self.limits["post"]
        return prospective_cost + reserve <= Decimal(price["operator_ceiling_usd"])

    def _usage(self, report, request, state, *, settle=True):
        c = self.controller
        records = c.usage_ledger.records
        matching = [item for item in records if item["generation"] == request.generation]
        require(len(records) == c.session_requests_used == self.attempted and len(matching) == 1
                and not c.usage_ledger.warnings, "usage_unknown")
        record = matching[0]
        receipt = c.usage_ledger.directory / (request.generation + ".json")
        require(record["generation"] == request.generation and receipt.is_file()
                and json.loads(receipt.read_bytes()) == record, "usage_readback_unknown")
        require((record["model"], record["source"], record["state"], record["outcome"])
                == (request.llm_settings.model, "provider", "reported", state), "usage_unknown")
        usage = record["usage"]
        price = self.plan["pricing"]
        uncached = (usage["input_tokens"] * Decimal(price["input_usd_per_million"])
                    + usage["output_tokens"] * Decimal(price["output_usd_per_million"])) / 1_000_000
        cached = (uncached - usage["cached_input_tokens"] * (Decimal(price["input_usd_per_million"])
                  - Decimal(price["cached_input_usd_per_million"])) / 1_000_000)
        report.update(usage=usage, estimated_usd_uncached=str(uncached), estimated_usd_cached_aware=str(cached))
        prospective_cost = self.estimated_uncached + uncached
        if settle:
            self.estimated_uncached = prospective_cost
        report["cumulative_estimated_usd_uncached"] = str(prospective_cost)
        require(0 < usage["input_tokens"] <= self.limits["planning_input_tokens_per_post"]
                and 0 < usage["output_tokens"] <= self.settings.llm.max_output_tokens, "token_limit")
        require(self._remaining_budget_allows(prospective_cost, self.limits["post"] - self.attempted), "budget_stop")

    def finish(self):
        """Record physical return separately, including after a failed trial."""
        c = self.controller
        require(c.state == "closed" and c.api_access_state == "closed" and not c.runtime.enabled
                and c.storage.physically_closed and c.audio.physically_closed and not c._jobs
                and (self.dispatch is None or self.dispatch.closed), "closure_unknown")
        persisted = db_rows(self.target)
        require(persisted[:len(self.rows)] == self.rows and len(persisted) <= self.attempted
                and not list(self.target.root.glob("audio/**/*.wav")), "closure_files_unknown")
        with closing(sqlite3.connect(self.target.database.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
                    and not db.execute("PRAGMA foreign_key_check").fetchone(), "closure_db_unknown")
        elapsed = self.clock() - self.started
        stages = [result["outcome"] for result in self.results]
        stages += ["UNKNOWN"] * (self.attempted - len(stages))
        stages += ["NOT_RUN"] * (self.limits["post"] - len(stages))
        if all(stage == "PASS" for stage in stages):
            final = "PASS"
        else:
            final = next((stage for stage in reversed(stages) if stage != "NOT_RUN"), "NOT_RUN")
            if final == "PASS":
                final = "UNKNOWN"
        close_start = None if c._close_started is None else c._close_started - self.started
        within_deadline = (close_start is not None and 0 <= close_start <= self.limits["close_start_seconds"]
                           and elapsed < self.limits["session_seconds"])
        if not within_deadline or (self.failed and final == "PASS"):
            final = "UNKNOWN"
        publish(self.evidence / "closure.json",
                dict(execution=self.execution, verdict_before_external_wait=final, owner_return=True,
                     elapsed_seconds=round(elapsed, 3), within_deadline=within_deadline,
                     close_started_seconds=None if close_start is None else round(close_start, 3),
                     stop_code=self.failed,
                     stage_verdicts=stages,
                     attempts=self.attempted, credential_read_attempts=self.key_reads,
                     dispatch_attempts=self.dispatch_count, wav_remaining=0,
                     sqlite_sha256=sha256(self.target.database.read_bytes()).hexdigest()))
        return final


def install_operator_menu(trial):
    """Expose the existing checks on the GUI thread for the approved operator."""
    from PySide6.QtWidgets import QMessageBox

    window = trial.window
    menu = window.menuBar().addMenu("S31 受入")

    def check(action):
        try:
            result = action()
        except Exception as error:
            trial.failed = trial.failed or (
                str(error) if type(error) is TrialError else "operator_check_unknown")
            trial.armed = None
            QMessageBox.warning(window, "S31 試験停止", trial.failed)
            return
        if result is None:
            window.statusBar().showMessage("S31 照合済み。固定手順の次へ進みます。", 5000)

    def assess():
        c = trial.controller
        require(c.api_access_state == "closed" and trial.pending is not None
                and c.idle_boundary() and not c.audio.busy,
                "assessment_entry")
        answer = None
        if c.snapshot.turns and c.snapshot.turns[-1].status == "SUCCEEDED":
            step = trial.steps[trial.attempted - 1]
            if "semantic_review" in step:
                checks = step["semantic_review"]
            elif step["role"] == "SUB":
                checks = "敬体・記憶、本人の発話、案内係の引用と描写"
            elif step["pairs"] == 0:
                checks = "敬体・本人の発話、集合場所、地図を開く描写、持ち物の提案"
            else:
                checks = "敬体・本人の発話、先ほどの持ち物と共有メモ、MAINで未知の合言葉、描写"
            result = QMessageBox.question(
                window, "S31 会話品質の判定",
                checks + "を確認しましたか。"
                "不適合は「いいえ」、判定できない場合は「Cancel」を選んでください。",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel, QMessageBox.Cancel)
            answer = {QMessageBox.Yes: True, QMessageBox.No: False}.get(result)
        report = trial.assess(semantic_ok=answer)
        next_step = report["outcome"] == "PASS" and trial.attempted < trial.limits["post"]
        window.statusBar().showMessage(
            "S31 判定 " + report["outcome"] +
            ("。次の固定会話を選んでください。" if next_step else "。通常の終了ボタンで閉じてください。"), 10000)
        return report

    def fill():
        require(trial.controller.idle_boundary() and trial.controller.api_access_state == "closed"
                and trial.attempted == len(trial.results) < trial.limits["post"]
                and not trial.failed and trial.armed is None and trial.pending is None
                and trial._selection(trial.step), "input_entry")
        window.editor.setPlainText(trial.step["input"])

    menu.addAction("固定入力をセット", lambda: check(fill))
    menu.addAction("準備対象の確認", lambda: check(trial.arm))
    menu.addAction("保存・音声・会話品質を評価", lambda: check(assess))
    return menu


def run_operator(app, fixture, runtime, *, rehearsal=False):
    """Trusted future operator composition. Connect only through the supplied runtime."""
    from PySide6.QtCore import QTimer, Qt
    from app.normal.controller import NormalController
    from app.normal.window import NormalWindow
    from app.s1.window import SleepFilter

    _, target, evidence, _ = fixture
    app.setQuitOnLastWindowClosed(False)
    controller = NormalController(target, mode="openai", runtime=runtime, parent=app)
    window = NormalWindow(controller)
    sleep_filter = SleepFilter(controller)
    app.installNativeEventFilter(sleep_filter)
    controller.closed.connect(app.quit)
    trial = None
    startup_deadline = monotonic() + 15
    timer = QTimer(window)
    deadline = QTimer(window)
    deadline.setSingleShot(True)
    deadline.setTimerType(Qt.TimerType.PreciseTimer)
    stack = ExitStack()

    def expired():
        if controller.closing:
            return
        trial.failed = trial.failed or "operator_deadline_unknown"
        trial.armed = None
        controller.begin_close()

    def bind():
        nonlocal trial
        if not (controller.presentation_ready and controller.idle_boundary()):
            if monotonic() < startup_deadline:
                return
            timer.stop()
            controller.begin_close()
            return
        timer.stop()
        try:
            trial = Trial(window, fixture, rehearsal=rehearsal)
            trial.instrument(stack)
            install_operator_menu(trial)
        except Exception:
            trial = None
            controller.begin_close()
            return
        deadline.timeout.connect(expired)
        deadline.start(trial.limits["close_start_seconds"] * 1000)
        window.show()

    timer.timeout.connect(bind)
    timer.start(15)
    try:
        with stack:
            code = app.exec()
    finally:
        deadline.stop()
        app.removeNativeEventFilter(sleep_filter)
    try:
        require(code == 0 and trial is not None, "operator_return_unknown")
        verdict = trial.finish()
    except Exception as error:
        reason = str(error) if type(error) is TrialError else "closure_unknown"
        publish(evidence / "termination.json", dict(
            outcome="UNKNOWN", code=reason, reason=None if trial is None else trial.failed))
        return 2
    return 0 if verdict == "PASS" else 2


def verify_launch(*, approved_head, plan_sha256, verifier_sha256, output_root, plan_path=PLAN):
    """Compare the future operator's approved binding before any data root or GUI exists."""
    def git(*args):
        return subprocess.check_output(["git", "-C", str(REPO), *args], text=True).strip()

    plan, plan_hash = load_plan(plan_path)
    expected = REPO / plan["output_root"]
    require(os.name == "nt" and Path.cwd().resolve() == REPO
            and Path(sys.executable).resolve() == (REPO / ".venv/Scripts/python.exe").resolve()
            and re.fullmatch("[0-9a-f]{40}", approved_head) is not None
            and git("rev-parse", "HEAD") == approved_head
            and Path(git("rev-parse", "--show-toplevel")).resolve() == REPO
            and git("branch", "--show-current") == plan["branch"]
            and not git("status", "--porcelain=v1", "--untracked-files=all"), "fixed_checkout")
    require(git("merge-base", plan["product_base"], approved_head) == plan["product_base"]
            and not git("diff", "--name-only", plan["product_base"], approved_head, "--", "app"),
            "product_base")
    require(plan_sha256 == plan_hash and verifier_sha256 == sha256(Path(__file__).read_bytes()).hexdigest(),
            "fixed_artifacts")
    require(Path(output_root) == expected and expected.parent == REPO / "outputs"
            and expected.parent.is_dir() and expected.parent.resolve() == expected.parent
            and not os.path.lexists(expected), "fixed_destination")
    require(subprocess.run(["git", "-C", str(REPO), "check-ignore", "--quiet", "--", plan["output_root"]],
                           check=False).returncode == 0, "destination_not_ignored")
    return expected


def main(argv=None):
    import argparse
    from PySide6.QtWidgets import QApplication

    parser = argparse.ArgumentParser(description="Run only after explicit approval of the exact S31 binding.")
    for option in ("approved-head", "plan-sha256", "verifier-sha256", "output-root"):
        parser.add_argument("--" + option, required=True)
    plans = parser.add_mutually_exclusive_group()
    plans.add_argument("--sequence", dest="plan_path", action="store_const", const=SEQUENCE_PLAN,
                       help="Use the original fixed MAIN/SUB/MAIN plan.")
    plans.add_argument("--product-sequence", dest="plan_path", action="store_const", const=PRODUCT_SEQUENCE_PLAN,
                       help="Use the product-oriented fixed MAIN/SUB/MAIN plan.")
    parser.set_defaults(plan_path=PLAN)
    binding = vars(parser.parse_args(argv))
    plan_path = binding.pop("plan_path")
    try:
        root = verify_launch(**binding, plan_path=plan_path)
        app = QApplication([])
        require(app.platformName().lower() == "windows", "windows_gui_required")
        fixture = seed(root, expected_plan_hash=binding["plan_sha256"], plan_path=plan_path)
        publish(fixture[2] / "operator-binding.json", dict(**binding, operator_pid=os.getpid()))
        return run_operator(app, fixture, SessionRuntime())
    except Exception as error:
        code = str(error) if type(error) is TrialError else "operator_unknown"
        sys.stderr.write("S31 stopped: " + code + "\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
