"""Versioned, local text Responses admission; never a provider token guarantee."""

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from math import isfinite
from threading import RLock
from time import monotonic, time


class CapacityReason(str, Enum):
    PERSONA = "persona_capacity"
    USER = "user_capacity"
    CONTEXT = "context_capacity"
    MODEL = "unsupported_model"
    REVISION = "capacity_revision_mismatch"
    EXPIRED = "capacity_information_expired"
    CLOCK = "clock_invalid"
    PROVIDER = "provider_capacity_error"


class CapacityRejected(ValueError):
    def __init__(self, reason: CapacityReason):
        self.reason = reason
        super().__init__(reason.value)


@dataclass(frozen=True, slots=True)
class ModelCapacity:
    model: str = "gpt-5-mini"
    revision: str = "gpt-5-mini-text-responses-20261020-r1"
    checked_at: str = "2026-10-20"
    expires_at: str = "2026-11-19T00:00:00Z"
    source: str = "https://developers.openai.com/api/docs/models/gpt-5-mini"
    request_format: str = "text-only-responses"
    context_window: int = 400_000
    maximum_output: int = 128_000
    output_reservation: int = 32_768
    estimation_margin: int = 8_192
    reasoning_effort: str = "minimal"
    truncation: str = "disabled"

    def check_cost(self, units: int) -> None:
        if type(units) is not int or units < 0 or units + self.estimation_margin + self.output_reservation > self.context_window:
            raise CapacityRejected(CapacityReason.CONTEXT)


CAPACITY = ModelCapacity()


class CapacityClock:
    """Process latch: rollback, skew or expiry needs explicit revalidation.

    No trusted external clock is assumed; arbitrary edits between processes
    cannot be detected. Restart never changes the bundled validity interval.
    """
    def __init__(self, wall=time, steady=monotonic):
        self.wall, self.steady = wall, steady
        self._lock = RLock()
        self._wall, self._steady = wall(), steady()
        self._last_wall, self._last_steady = self._wall, self._steady
        self._latched = False
        self._expired = False

    def validate(self, captured=CAPACITY, *, model=None) -> None:
        with self._lock:
            try:
                now, tick = self.wall(), self.steady()
            except Exception:
                self._latched = True
                raise CapacityRejected(CapacityReason.CLOCK) from None
            if not all(type(value) in (int, float) and isfinite(value)
                       for value in (now, tick, self._wall, self._steady, self._last_wall, self._last_steady)):
                self._latched = True
                raise CapacityRejected(CapacityReason.CLOCK)
            if (now < self._last_wall or tick < self._last_steady
                    or abs((now - self._wall) - (tick - self._steady)) > 5):
                self._latched = True
            if self._latched:
                raise CapacityRejected(CapacityReason.CLOCK)
            self._last_wall, self._last_steady = now, tick
            if type(captured) is not ModelCapacity or captured != CAPACITY:
                raise CapacityRejected(CapacityReason.REVISION)
            if model is not None and model != captured.model:
                raise CapacityRejected(CapacityReason.MODEL)
            start = datetime.fromisoformat(captured.checked_at).replace(tzinfo=timezone.utc).timestamp()
            end = datetime.fromisoformat(captured.expires_at.replace("Z", "+00:00")).timestamp()
            if now < start:
                self._latched = True
                raise CapacityRejected(CapacityReason.CLOCK)
            if now >= end or self._expired:
                self._expired = True
                raise CapacityRejected(CapacityReason.EXPIRED)

    def reconfirm(self, captured=CAPACITY, *, model=None) -> None:
        """Explicit caller action after checking OS UTC; no validity extension."""
        with self._lock:
            old = (self._wall, self._steady, self._last_wall, self._last_steady, self._latched, self._expired)
            try:
                try:
                    wall, tick = self.wall(), self.steady()
                except Exception:
                    raise CapacityRejected(CapacityReason.CLOCK) from None
                self._wall, self._steady, self._latched = wall, tick, False
                self._last_wall, self._last_steady, self._expired = wall, tick, False
                self.validate(captured, model=model)
            except Exception:
                expired = self._expired
                (self._wall, self._steady, self._last_wall, self._last_steady,
                 self._latched, self._expired) = old
                # A failed recheck must not erase its own expiry/anomaly
                # observation when restoring the previous trusted baseline.
                self._latched = True
                self._expired |= expired
                raise


CAPACITY_CLOCK = CapacityClock()


def admit_content(instructions: str, user: str, *, model="gpt-5-mini", clock=CAPACITY_CLOCK):
    """Run before request/ticket creation, editor ack and supersession."""
    if type(instructions) is not str or type(user) is not str or not user.strip():
        raise ValueError("valid instructions and nonempty user required")
    persona_bytes, user_bytes = len(instructions.encode("utf-8")), len(user.encode("utf-8"))
    if persona_bytes > 262_144:
        raise CapacityRejected(CapacityReason.PERSONA)
    if user_bytes > 16_384:
        raise CapacityRejected(CapacityReason.USER)
    clock.validate(CAPACITY, model=model)
    CAPACITY.check_cost(persona_bytes + user_bytes + 128)
    return CAPACITY
