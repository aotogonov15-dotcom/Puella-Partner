"""Hold reviewed speech from three participant-authored turns in one Main."""

from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path

from app.normal.irodori_launch import canonical
from app.s1.model import MAX_TEXT_BYTES
from app.s11 import free_input_voice_gate as scope, gate
from app.s11.managed_sequence_verify import _check_generated_absent
from app.s11.paid_voice_gate import CHARACTER, CLOSE_START_SECONDS, CONVERSATIONS, MAX_CLIP_BYTES, OVERALL_SECONDS
from scripts import s31_structured_sub_trial as s31
from scripts.s46_paid_voice_trial import PaidVoiceTrial


def load_plan():
    raw = (s31.REPO / scope.SCOPE_PATH).read_bytes()
    fingerprint = sha256(raw).hexdigest()
    s31.require(fingerprint == scope.SCOPE_SHA256, "s49_paid_plan")
    plan = json.loads(raw)
    limits, price, settings = (plan[key] for key in ("limits", "pricing", "settings"))
    steps = [dict(role="MAIN", pairs=pairs) for pairs in range(3)]
    voice_plan = scope.FreeInputVoicePlan
    voice_limits = dict(clips_per_turn=voice_plan.clips_per_turn, clip_utf8_bytes=MAX_CLIP_BYTES,
                        generate=voice_plan.max_clips, playback=voice_plan.max_clips)
    estimate = (limits["planning_input_tokens_per_post"] * Decimal(price["input_usd_per_million"])
                + settings["max_output_tokens"] * Decimal(price["output_usd_per_million"])) * len(steps) / 1_000_000
    s31.require(plan["trial"] == scope.INVOCATION and plan["output_root"] == f"outputs/{scope.INVOCATION}"
                and plan["steps"] == steps and set(plan["conversations"]) == {"MAIN"}
                and plan["conversations"]["MAIN"]["id"] == CONVERSATIONS["MAIN"]
                and plan["profile"]["character_id"] == CHARACTER
                and plan["voice_limits"] == voice_limits
                and limits["close_start_seconds"] == CLOSE_START_SECONDS and limits["session_seconds"] == OVERALL_SECONDS
                and (limits["post"], limits["credential_reads"], limits["retry"]) == (len(steps), len(steps), 0)
                and estimate == Decimal(price["planning_total_usd"]) < Decimal(price["operator_ceiling_usd"])
                == Decimal("0.05"), "s49_paid_plan")
    return plan, fingerprint


class FreeInputVoiceTrial(PaidVoiceTrial):
    """Admit exactly the editable draft submitted by the ordinary Send action."""

    _session_type = scope.FreeInputVoiceSession

    def __init__(self, window, fixture, *, player_factory, session, player):
        s31.require(type(session) is self._session_type
                    and fixture[1].root == Path(session.plan.root) / "chat"
                    and fixture[2] == Path(session.plan.root) / "evidence", "s49_scope")
        super().__init__(window, fixture, player_factory=player_factory, session=session, player=player)

    def _pinned_plan(self, session):
        plan, plan_hash = load_plan()
        s31.require(session.plan.record()["paid_chat_plan"] == dict(path=scope.SCOPE_PATH, sha256=plan_hash),
                    "s49_paid_plan")
        return plan

    def send_ready(self):
        c = self.controller
        n = len(self.results)
        return (not self.failed and self.armed is None and self.pending is None
                and len(self.rows) == self.attempted == self.key_reads == self.dispatch_count
                == c.session_requests_used == n < self.limits["post"]
                and all(result["outcome"] == "PASS" for result in self.results)
                and c.api_access_state in ("closed", "enabled") and self._arm_ready(c.api_access_state)
                and self._can_arm_at(self.clock()) and self._budget_ready())

    def arm_input(self, text):
        """Check the previous receipts and freeze a single explicitly submitted draft."""
        send_started_at = self.clock()
        s31.require(self.send_ready() and self.controller.api_access_state == "enabled", "s49_send_not_ready")
        s31.require(type(text) is str and bool(text.strip()) and "\x00" not in text, "s49_input_invalid")
        try:
            s31.require(len(text.encode("utf-8")) <= MAX_TEXT_BYTES, "s49_input_invalid")
        except UnicodeError:
            raise s31.TrialError("s49_input_invalid") from None
        self._verify_prior_return()
        self._arm(text, api_access_state="enabled")
        self.send_started_at = send_started_at

    def _verify_prior_return(self):
        self.verify_paid_evidence()
        plan = self.session.plan
        self.verify_registered_source()
        if self.results:
            expected = sum(result["registered_chunks"] for result in self.results)
            s31.require(self.session.verify_playback() == expected, "s49_prior_return")
        _check_generated_absent(Path(plan.root), Path(plan.registered_pin.path))

    def verify_registered_source(self):
        plan = self.session.plan
        plan.verify_registered()
        s31.require(gate.read_bounded(self.evidence / "registered-source.json")
                    == canonical(plan.registered_evidence()) + b"\n", "s49_registered_receipt_unknown")

    def _admit(self, request):
        # Preparation may wait for the local memory job. Recheck on its return
        # before accepting a request that is allowed to reach the registry.
        self._verify_prior_return()
        return super()._admit(request)

    def _verified_speech(self, semantic_ok):
        identity = super()._verified_speech(semantic_ok)
        self._verify_prior_return()
        s31.require(self.preview is not None and self.preview["step"] == self.attempted
                    and self.preview["usage_state"] == "RECONCILED", "s49_meter_unknown")
        self._paid_receipt_hashes(self._current_paid_receipts(self.pending))
        return identity

    def _timing(self, clips):
        saved_at = self.preview["observed_at"]
        s31.require(self.started <= self.send_started_at <= self.pending[3] <= saved_at
                    <= self.review_confirmed_at, "s49_timing_unknown")
        return dict(super()._timing(clips), send_started_at=self.send_started_at, save_confirmed_at=saved_at,
                    send_to_save_seconds=round(saved_at - self.send_started_at, 3))

    def arm(self):
        raise s31.TrialError("s49_explicit_send_required")

    def _can_arm_at(self, now):
        return (self._day_current() and not self.session.cancelled
                and now + self.settings.llm.total_timeout_seconds < self.started + self.limits["close_start_seconds"])

    def _input_active(self, armed_at):
        return self._can_arm_at(self.clock())

    def _budget_ready(self):
        return self._remaining_budget_allows(self.estimated_uncached, self.limits["post"] - len(self.results))

    def _send_window(self):
        return super()._send_window() and self._budget_ready()

    def _check_quality(self, reply, roles, step):
        # Canonical speech must exist. The participant judges the reply against their own message.
        s31.require(bool(roles[0]), "missing_own_speech")
