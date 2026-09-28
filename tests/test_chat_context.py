"""Frozen Phase E-B1 domain and recent-pairs-v1 contract."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, fields
from hashlib import sha256
import json

import pytest

from app.models.chat_context import (
    ChatContextSnapshot,
    ContextValidationError,
    HistoricalPair,
    build_recent_pairs_context,
)
from app.models.conversation import (
    Conversation,
    ConversationId,
    ConversationState,
    PersistedTurn,
    Turn,
    TurnId,
    TurnState,
)


CONVERSATION_ID = ConversationId("a" * 32)
CHARACTER_ID = "character-jp"


def row(
    seq: int,
    state: TurnState = TurnState.SUCCEEDED,
    user: str = "user",
    assistant: str | None = "assistant",
    *,
    conversation_id: ConversationId = CONVERSATION_ID,
) -> PersistedTurn:
    return PersistedTurn(
        Turn(TurnId(f"{seq:032x}"), conversation_id, seq, state),
        user,
        assistant,
    )


def build(
    history: list[PersistedTurn] | tuple[PersistedTurn, ...] = (),
    *,
    seq: int = 100,
    instructions: str = "persona",
    current_user_text: str = "current",
    revision: int = 7,
) -> ChatContextSnapshot:
    return build_recent_pairs_context(
        conversation=Conversation(CONVERSATION_ID, CHARACTER_ID, ConversationState.LIVE),
        current_turn=Turn(TurnId("f" * 32), CONVERSATION_ID, seq, TurnState.PENDING),
        current_user_text=current_user_text,
        instructions=instructions,
        conversation_revision=revision,
        persisted_turns=history,
    )


def test_zero_history_and_canonical_digest() -> None:
    snapshot = build()
    assert snapshot.historical_pairs == ()
    assert snapshot.history_upper_seq == 99
    assert snapshot.policy_version == "recent-pairs-v1"
    assert snapshot.used_units == len("persona") + len("current") + 128
    expected = ["recent-pairs-v1", CHARACTER_ID, "a" * 32, "f" * 32, 100, 7,
                "persona", [], "current"]
    canonical = json.dumps(expected, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert snapshot.canonical_bytes() == canonical
    assert snapshot.persona_sha256 == sha256(b"persona").hexdigest()
    assert snapshot.context_sha256 == sha256(canonical).hexdigest()


def test_one_and_multiple_successes_are_oldest_first() -> None:
    assert [pair.turn_seq for pair in build([row(1)]).historical_pairs] == [1]
    snapshot = build([row(3), row(1), row(2)])
    assert [pair.turn_seq for pair in snapshot.historical_pairs] == [1, 2, 3]
    assert [pair.assistant_text for pair in snapshot.historical_pairs] == ["assistant"] * 3


@pytest.mark.parametrize("state", [
    TurnState.FAILED, TurnState.CANCELLED, TurnState.INTERRUPTED,
    TurnState.REJECTED, TurnState.PENDING,
])
def test_non_success_history_is_excluded_even_with_assistant_text(state: TurnState) -> None:
    assert build([row(1, state, assistant="UI error or partial text")]).historical_pairs == ()


@pytest.mark.parametrize("user,assistant", [("", "assistant"), ("user", None), ("user", "")])
def test_incomplete_success_pair_is_excluded(user: str, assistant: str | None) -> None:
    assert build([row(1, user=user, assistant=assistant)]).historical_pairs == ()


def test_only_same_conversation_and_earlier_sequences_are_eligible() -> None:
    other = ConversationId("b" * 32)
    snapshot = build([row(1), row(2, conversation_id=other), row(100), row(101)])
    assert [pair.turn_seq for pair in snapshot.historical_pairs] == [1]


def test_twelve_pair_limit_is_independent_of_budget() -> None:
    assert len(build([row(seq) for seq in range(1, 13)]).historical_pairs) == 12
    snapshot = build([row(seq) for seq in range(1, 15)])
    assert [pair.turn_seq for pair in snapshot.historical_pairs] == list(range(3, 15))


def test_first_non_fitting_pair_stops_without_searching_older_small_pair() -> None:
    # Mandatory content uses 32,896 units; remaining budget is 32,640.
    big = row(3, user="u" * 16_384, assistant="a" * 16_129)
    small = row(1, user="old", assistant="small")
    assert build([small, big], instructions="p" * 16_384,
                 current_user_text="c" * 16_384).historical_pairs == ()

    newest = row(4, user="new", assistant="answer")
    snapshot = build([small, big, newest], instructions="p" * 16_384,
                     current_user_text="c" * 16_384)
    assert [pair.turn_seq for pair in snapshot.historical_pairs] == [4]


def test_exact_total_budget_and_one_unit_over() -> None:
    exact = row(1, user="u" * 16_384, assistant="a" * 16_128)
    one_over = row(1, user="u" * 16_384, assistant="a" * 16_129)
    kwargs = {"instructions": "p" * 16_384, "current_user_text": "c" * 16_384}
    snapshot = build([exact], **kwargs)
    assert snapshot.used_units == 65_536
    assert [pair.turn_seq for pair in snapshot.historical_pairs] == [1]
    assert build([one_over], **kwargs).historical_pairs == ()


def test_persona_and_current_user_exact_maximum_and_over() -> None:
    assert len(build(instructions="p" * 16_384).instructions.encode("utf-8")) == 16_384
    assert len(build(current_user_text="u" * 16_384).current_user_text.encode("utf-8")) == 16_384
    with pytest.raises(ContextValidationError, match="persona exceeds"):
        build(instructions="p" * 16_385)
    with pytest.raises(ContextValidationError, match="current user"):
        build(current_user_text="u" * 16_385)


def test_utf8_byte_accounting_for_ascii_japanese_and_multibyte_unicode() -> None:
    assert build(instructions="a", current_user_text="a").used_units == 130
    snapshot = build([row(1, user="日", assistant="😀")],
                     instructions="日", current_user_text="😀")
    assert snapshot.used_units == (3 + 64) + (4 + 64) + (3 + 64) + (4 + 64)
    assert snapshot.persona_sha256 == sha256("日".encode("utf-8")).hexdigest()
    assert "日".encode("utf-8") in snapshot.canonical_bytes()
    assert "😀".encode("utf-8") in snapshot.canonical_bytes()
    assert len(build(instructions="日" * 5_461).instructions.encode("utf-8")) == 16_383
    with pytest.raises(ContextValidationError, match="persona exceeds"):
        build(instructions="日" * 5_462)
    with pytest.raises(ContextValidationError, match="current user"):
        build(current_user_text="😀" * 4_097)


def test_repeated_construction_is_identical_and_preserves_unicode_codepoints() -> None:
    history = [row(2, user="が", assistant="か\u3099"), row(1)]
    first = build(history, instructions="人格😀")
    second = build(list(reversed(history)), instructions="人格😀")
    assert first == second
    assert first.canonical_bytes() == second.canonical_bytes()
    assert first.context_sha256 == second.context_sha256
    assert "か\u3099".encode("utf-8") in first.canonical_bytes()


def test_snapshot_is_deeply_immutable_and_isolated_from_input_list() -> None:
    history = [row(1)]
    snapshot = build(history)
    history.append(row(2))
    assert [pair.turn_seq for pair in snapshot.historical_pairs] == [1]
    with pytest.raises(FrozenInstanceError):
        snapshot.current_user_text = "changed"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        snapshot.historical_pairs[0].assistant_text = "changed"  # type: ignore[misc]
    with pytest.raises(TypeError):
        snapshot.historical_pairs[0] = HistoricalPair(TurnId("1" * 32), 1, "x", "y")  # type: ignore[index]
    direct_pairs = [HistoricalPair(TurnId("1" * 32), 1, "x", "y")]
    direct = ChatContextSnapshot(CONVERSATION_ID, CHARACTER_ID, TurnId("f" * 32),
                                 100, "current", "persona", direct_pairs, 7, 99)  # type: ignore[arg-type]
    direct_pairs.clear()
    assert len(direct.historical_pairs) == 1


def test_persistent_ids_and_domain_values_have_no_execution_capability() -> None:
    conversation = Conversation(CONVERSATION_ID, CHARACTER_ID, ConversationState.DELETED)
    turn = Turn(TurnId("1" * 32), CONVERSATION_ID, 1, TurnState.CANCELLED)
    persisted = PersistedTurn(turn, "saved user", None)
    assert conversation.character_id == CHARACTER_ID
    assert persisted.turn.state is TurnState.CANCELLED
    assert {field.name for field in fields(conversation)} == {
        "conversation_id", "character_id", "state"
    }
    assert {field.name for field in fields(turn)} == {
        "turn_id", "conversation_id", "turn_seq", "state"
    }
    assert not any(name in {field.name for field in fields(build())} for name in (
        "activation_id", "character_session", "runtime", "worker", "speech", "playback"
    ))
    for value in (conversation, turn, persisted, build()):
        assert not hasattr(value, "try_commit_start")
        assert not hasattr(value, "dispatch")


def test_invalid_domain_and_context_values_fail_explicitly() -> None:
    with pytest.raises(ValueError, match="lowercase hexadecimal"):
        ConversationId("A" * 32)
    with pytest.raises(ValueError, match="positive"):
        Turn(TurnId("1" * 32), CONVERSATION_ID, 0, TurnState.PENDING)
    with pytest.raises(ContextValidationError, match="LIVE"):
        build_recent_pairs_context(
            conversation=Conversation(CONVERSATION_ID, CHARACTER_ID, ConversationState.DELETED),
            current_turn=Turn(TurnId("f" * 32), CONVERSATION_ID, 100, TurnState.PENDING),
            current_user_text="hi", instructions="persona", conversation_revision=1,
            persisted_turns=(),
        )
    with pytest.raises(ContextValidationError, match="duplicate"):
        build([row(1), row(1)])
    with pytest.raises(ContextValidationError, match="valid UTF-8"):
        build(instructions="\ud800")
