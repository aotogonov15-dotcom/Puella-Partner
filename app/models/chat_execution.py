"""Typed provider facts and volatile worker-to-owner events."""

from dataclasses import dataclass
from enum import Enum

from app.models.persistence import ProviderFailure


class ResponseCompleteness(str, Enum):
    UNVERIFIED = "unverified"
    COMPLETE = "complete"
    INCOMPLETE = "incomplete"
    INVALID = "invalid"
    EMPTY = "empty"
    ERROR = "error"


class ChatExecutionEventKind(str, Enum):
    FINAL = "final"
    FAILURE = "failure"
    CANCELLED = "cancelled"
    FINISHED = "finished"


@dataclass(frozen=True, slots=True)
class ChatExecutionEvent:
    kind: ChatExecutionEventKind
    result: object = None
    failure: ProviderFailure | None = None
