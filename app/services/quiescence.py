"""Small event-driven helper for owner quiescence surfaces."""

from __future__ import annotations

from contextlib import contextmanager
from functools import wraps
from typing import Any, Callable, Iterator, Protocol, TypeVar

import shiboken6


class _Signal(Protocol):
    def emit(self) -> None: ...


class QuiescenceTracker:
    """Publish predicate transitions and keep synchronous mutations observable."""

    def __init__(self, predicate: Callable[[], bool], signal: _Signal) -> None:
        self._predicate = predicate
        self._signal = signal
        self._activity_depth = 0
        self._last_value = predicate()

    @property
    def activity_in_progress(self) -> bool:
        return self._activity_depth != 0

    def notify_if_changed(self) -> None:
        current = self._predicate()
        if current == self._last_value:
            return
        self._last_value = current
        try:
            self._signal.emit()
        except RuntimeError:
            # A zero-delay callback can outlive its QObject during teardown.
            pass

    def notify(self) -> None:
        """Publish a broader completion-boundary change, including duplicates."""

        self._last_value = self._predicate()
        try:
            self._signal.emit()
        except RuntimeError:
            pass

    @contextmanager
    def activity(self) -> Iterator[None]:
        self._activity_depth += 1
        try:
            yield
        finally:
            self._activity_depth -= 1
            # Nested synchronous callbacks remain one atomic owner mutation.
            # Publish only after the outermost entry point has committed.
            if self._activity_depth == 0:
                self.notify_if_changed()


_Return = TypeVar("_Return")


def tracks_quiescence(
    method: Callable[..., _Return],
) -> Callable[..., _Return]:
    """Wrap one public/callback mutation in its owner's activity boundary."""

    @wraps(method)
    def wrapped(self: Any, *args: Any, **kwargs: Any) -> _Return:
        if not shiboken6.isValid(self):
            return None  # type: ignore[return-value]
        with self._quiescence.activity():
            return method(self, *args, **kwargs)

    return wrapped
