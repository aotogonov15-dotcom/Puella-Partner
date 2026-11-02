"""Immutable, synthetic two-request plan. A preview never grants live access."""
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
import json

from app.llm.http_client import ENDPOINT, _body
from app.llm.responses import build_payload
from app.models.llm_settings import LLMSettings
from app.s1.model import CHARACTERS, MAX_TEXT_BYTES, Request

BASE_COMMIT = "2e92608b7c1d8b509e236fd8dd2dec58b111ef44"
INSTRUCTIONS = "あなたは接続確認用の合成キャラクターです。日本語の一文で返答してください。"
INPUTS = ("接続確認です。確認しました、とだけ返答してください。",
          "停止確認用です。短い日本語の文章を返してください。")
MODEL_URL = "https://developers.openai.com/api/docs/models/gpt-4.1-mini"
DEPRECATIONS_URL = "https://developers.openai.com/api/docs/deprecations"
SPEND_URL = "https://developers.openai.com/api/docs/guides/spend-limits"


class TrialFailure(Exception):
    def __init__(self, code="validation"):
        self.code = code if code in {"validation", "persistence", "provider", "stopped",
                                     "unconfirmed", "closed", "complete", "expired"} else "validation"
        super().__init__(self.code)


@dataclass(frozen=True)
class TrialPlan:
    model: str = "gpt-4.1-mini"
    instructions: str = INSTRUCTIONS
    inputs: tuple[str, str] = INPUTS
    max_posts: int = 2
    cap_usd: Decimal = Decimal("0.05")
    input_token_budget: int = 2048
    input_usd_per_million: Decimal = Decimal("0.40")
    output_usd_per_million: Decimal = Decimal("1.60")
    checked_on: date = date(2026, 11, 3)
    shutdown_on: date = date(2027, 1, 14)

    @property
    def settings(self):
        return LLMSettings(model=self.model, max_output_tokens=64, read_timeout_seconds=10,
                           total_timeout_seconds=30, max_input_bytes=1024, reasoning_effort=None)

    @property
    def estimated_per_request_usd(self):
        return (self.input_token_budget * self.input_usd_per_million +
                64 * self.output_usd_per_million) / Decimal(1000000)

    @property
    def estimated_total_usd(self):
        return self.max_posts * self.estimated_per_request_usd

    def validate(self, today=None):
        if type(self) is not TrialPlan:
            raise TrialFailure()
        for value in (self.cap_usd, self.input_usd_per_million, self.output_usd_per_million):
            if type(value) is not Decimal or not value.is_finite() or value <= 0:
                raise TrialFailure()
        if (type(self.max_posts) is not int or type(self.input_token_budget) is not int
                or type(self.model) is not str or type(self.instructions) is not str
                or type(self.inputs) is not tuple or not all(type(v) is str for v in self.inputs)
                or type(self.checked_on) is not date or type(self.shutdown_on) is not date
                or self != TrialPlan()):
            raise TrialFailure()
        current = date.today() if today is None else today
        if type(current) is not date:
            raise TrialFailure()
        if current >= self.shutdown_on or current < self.checked_on:
            raise TrialFailure("expired")
        self.settings.validate()
        if self.estimated_total_usd > self.cap_usd / 2:
            raise TrialFailure()

    def request(self, index):
        if type(index) is not int or not 0 <= index < 2:
            raise TrialFailure()
        cid, name, _ = CHARACTERS[index]
        return Request("synthetic-trial-generation-" + str(index),
                       "synthetic-trial-conversation-" + str(index), cid, name,
                       self.instructions, self.inputs[index], (), provider="openai-http-offline",
                       max_output_bytes=MAX_TEXT_BYTES, llm_settings=self.settings)

    def body(self, index):
        return _body(build_payload(self.request(index)), self.settings.read_timeout_seconds)

    def matches(self, request, index):
        try:
            self.validate()
            expected = self.request(index)
            fields = ("character_id", "character_name", "persona", "user", "history",
                      "provider", "max_output_bytes", "llm_settings")
            return (all(getattr(request, name) == getattr(expected, name) for name in fields)
                    and _body(build_payload(request), self.settings.read_timeout_seconds) == self.body(index))
        except Exception:
            return False

    def _manifest(self):
        return {"schema": "puella-s4-trial-v1", "base_commit": BASE_COMMIT,
                "model": self.model, "endpoint": ENDPOINT, "max_posts": self.max_posts,
                "cap_usd": str(self.cap_usd), "input_tokens_assumed_per_request": self.input_token_budget,
                "max_output_tokens_per_request": 64, "input_token_count_verified": False,
                "input_usd_per_million": str(self.input_usd_per_million),
                "output_usd_per_million": str(self.output_usd_per_million),
                "price_checked_on": self.checked_on.isoformat(),
                "model_deprecated": True, "model_shutdown_on": self.shutdown_on.isoformat(),
                "read_timeout_seconds": 10, "total_timeout_seconds": 30,
                "second_stop": "first_delta_or_2_seconds; final-first follows S0",
                "credential_method": "separately approved masked local session-memory input; no discovery",
                "requests": [{"index": i, "body": json.loads(self.body(i)),
                              "body_sha256": sha256(self.body(i)).hexdigest(),
                              "instructions_plus_input_utf8_bytes": len((self.instructions+self.inputs[i]).encode())}
                             for i in range(2)]}

    @property
    def fingerprint(self):
        data = json.dumps(self._manifest(), ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False).encode()
        return sha256(data).hexdigest()

    def preview(self, today=None):
        current = date.today() if today is None else today
        self.validate(current)
        result = self._manifest()
        pending = ["live_gate_closed", "live_execution_not_approved", "credential_acquisition_not_approved",
                   "project_access_unverified", "input_token_count_unverified", "deprecated_model_confirmation"]
        if current > self.checked_on + timedelta(days=7):
            pending.append("refresh_model_and_price_information")
        result.update(plan_sha256=self.fingerprint, live_ready=False, live_gate="CLOSED",
                      live_blockers=pending, estimated_total_usd=str(self.estimated_total_usd),
                      estimate_is_billing_hard_cap=False,
                      sources=[MODEL_URL, DEPRECATIONS_URL, SPEND_URL])
        return result
