"""Immutable identity captured at the start of one UI chat submission."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ChatSubmission:
    """One editor value captured before submission can re-enter through Qt."""

    submission_id: int
    user_text: str
    input_revision: int
