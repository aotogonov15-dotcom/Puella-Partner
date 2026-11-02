"""Non-refundable reservations shared across one synthetic trial's workers."""
from dataclasses import dataclass
from hashlib import sha256
from threading import Lock

from .plan import TrialFailure


@dataclass(frozen=True)
class Reservation:
    index: int
    digest: str


class TrialBudget:
    def __init__(self, plan):
        plan.validate()
        self.plan = plan
        self._lock = Lock()
        self._reservations = []
        self._posted = set()
        self._second_allowed = False
        self._halt_reason = None

    def _check(self, index, request):
        if (self._halt_reason is not None or type(index) is not int or index != len(self._reservations)
                or not 0 <= index < self.plan.max_posts or (index == 1 and not self._second_allowed)
                or not self.plan.matches(request, index)):
            raise TrialFailure()

    def can_prepare(self, index, request):
        with self._lock:
            self._check(index, request)
        return True

    def reserve(self, index, request):
        with self._lock:
            self._check(index, request)
            reservation = Reservation(index, sha256(self.plan.body(index)).hexdigest())
            self._reservations.append(reservation)
            return reservation

    def before_post(self, reservation, body):
        with self._lock:
            index = getattr(reservation, "index", None)
            if (self._halt_reason is not None or type(index) is not int
                    or not 0 <= index < len(self._reservations)
                    or self._reservations[index] is not reservation or index in self._posted
                    or type(body) is not bytes or sha256(body).hexdigest() != reservation.digest):
                self._halt_reason = "validation"
                raise TrialFailure()
            # This is a conservative HTTP attempt count, not proof of server receipt.
            self._posted.add(index)

    def confirm_first_saved_and_closed(self):
        with self._lock:
            if (self._halt_reason is not None or len(self._reservations) != 1
                    or self._posted != {0} or self._second_allowed):
                raise TrialFailure()
            self._second_allowed = True

    def halt(self, reason):
        checked = TrialFailure(reason).code
        with self._lock:
            if self._halt_reason is None:
                self._halt_reason = checked

    @property
    def reserved_count(self):
        with self._lock:
            return len(self._reservations)

    @property
    def post_attempt_count(self):
        with self._lock:
            return len(self._posted)

    def summary(self):
        with self._lock:
            return {"reserved_posts": len(self._reservations), "post_attempts": len(self._posted),
                    "halted": self._halt_reason is not None, "halt_reason": self._halt_reason,
                    "estimated_reserved_usd": str(len(self._reservations)*self.plan.estimated_per_request_usd),
                    "cap_usd": str(self.plan.cap_usd), "estimate_is_billing_hard_cap": False}
