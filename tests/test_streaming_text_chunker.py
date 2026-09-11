from __future__ import annotations

import random

import pytest

from app.services.streaming_text_chunker import (
    ChunkingLimitExceeded,
    StreamingTextChunker,
    TextChunk,
)


def chunk_with_parts(text: str, parts: list[str], **settings: int) -> list[TextChunk]:
    chunker = StreamingTextChunker(**settings)
    chunks: list[TextChunk] = []
    for part in parts:
        chunks.extend(chunker.feed(part))
    chunks.extend(chunker.finish())
    assert "".join(chunk.raw_text for chunk in chunks) == text
    return chunks


def test_japanese_ascii_newline_and_pending_quote_tail_are_lossless() -> None:
    text = "これは文です。「本当です！？」\n次です? 終わり。"
    chunks = chunk_with_parts(
        text,
        ["これは文です。「本当です！", "？」", "\n次です? 終わり。"],
        min_chars=1,
    )
    assert [chunk.raw_text for chunk in chunks] == [
        "これは文です。",
        "「本当です！？」\n",
        "次です? ",
        "終わり。",
    ]


def test_nested_and_mismatched_brackets_are_literal_and_lossless() -> None:
    text = "「（内側です。）続き」外です。]次です！"
    chunks = chunk_with_parts(text, list(text), min_chars=1)
    assert "".join(chunk.raw_text for chunk in chunks) == text
    assert chunks[0].raw_text == "「（内側です。）続き」外です。"


def test_unclosed_bracket_obeys_hard_max_and_carries_parser_state() -> None:
    text = "「" + "あ" * 25 + "。まだ続く"
    chunks = chunk_with_parts(
        text,
        [text],
        min_chars=2,
        soft_max_chars=6,
        hard_max_chars=10,
    )
    assert all(len(chunk.raw_text) <= 10 for chunk in chunks)
    assert [len(chunk.raw_text) for chunk in chunks[:-1]] == [10, 10, 10]


def test_first_legal_boundary_after_soft_max_is_used_before_hard_max() -> None:
    text = "abcdefghijk lmno"
    chunks = chunk_with_parts(
        text,
        [text],
        min_chars=3,
        soft_max_chars=10,
        hard_max_chars=15,
    )
    assert [chunk.raw_text for chunk in chunks] == ["abcdefghijk ", "lmno"]


@pytest.mark.parametrize(
    "text",
    [
        "短い",
        "句読点のない文章" * 30,
        " 前後の空白です。\r\n次です！  ",
        "URL https://example.com/a.b はそのままです。",
        "家族👨‍👩‍👧‍👦とe\u0301と✈️を壊しません。",
        "「そうです。」と説明した。次です。",
    ],
)
def test_results_do_not_depend_on_any_single_split_position(text: str) -> None:
    settings = {"min_chars": 3, "soft_max_chars": 18, "hard_max_chars": 25}
    expected = chunk_with_parts(text, [text], **settings)
    for split in range(len(text) + 1):
        actual = chunk_with_parts(text, [text[:split], text[split:]], **settings)
        assert actual == expected


def test_random_and_character_delta_partitions_are_identical() -> None:
    text = "最初の文章です。「引用です！？」\n次の長い文章をここへ書きます。emoji👩‍💻も含みます。"
    settings = {"min_chars": 4, "soft_max_chars": 18, "hard_max_chars": 25}
    expected = chunk_with_parts(text, [text], **settings)
    assert chunk_with_parts(text, list(text), **settings) == expected
    randomizer = random.Random(20260909)
    for _ in range(50):
        cuts = sorted(randomizer.sample(range(1, len(text)), randomizer.randrange(1, 8)))
        starts = [0, *cuts]
        ends = [*cuts, len(text)]
        assert chunk_with_parts(
            text,
            [text[start:end] for start, end in zip(starts, ends)],
            **settings,
        ) == expected


def test_finish_once_abort_and_feed_after_terminal() -> None:
    chunker = StreamingTextChunker(min_chars=1)
    assert chunker.feed("remainder") == []
    assert [chunk.raw_text for chunk in chunker.finish()] == ["remainder"]
    assert chunker.finish() == []
    with pytest.raises(RuntimeError):
        chunker.feed("late")

    aborted = StreamingTextChunker(min_chars=1)
    aborted.feed("discard me")
    aborted.abort()
    aborted.abort()
    assert aborted.finish() == []
    with pytest.raises(RuntimeError):
        aborted.feed("late")


def test_punctuation_only_span_is_retained_but_silent() -> None:
    chunks = chunk_with_parts(
        " ！？\n",
        [" ！", "？\n"],
        min_chars=1,
        soft_max_chars=4,
        hard_max_chars=4,
    )
    assert len(chunks) == 1
    assert not chunks[0].is_speakable
    assert chunks[0].speech_text is None


def test_graphemes_are_not_split_and_impossible_cluster_fails() -> None:
    text = "A👩‍💻B" * 5
    chunks = chunk_with_parts(
        text,
        list(text),
        min_chars=1,
        soft_max_chars=6,
        hard_max_chars=8,
    )
    assert all(not chunk.raw_text.endswith("\u200d") for chunk in chunks)
    assert all(len(chunk.raw_text) <= 8 for chunk in chunks)

    impossible = StreamingTextChunker(min_chars=1, soft_max_chars=2, hard_max_chars=2)
    with pytest.raises(ChunkingLimitExceeded):
        impossible.feed("👩‍💻X")


def test_giant_unfinished_grapheme_aborts_without_retaining_input() -> None:
    chunker = StreamingTextChunker(
        min_chars=1,
        soft_max_chars=50,
        hard_max_chars=100,
    )

    with pytest.raises(ChunkingLimitExceeded):
        chunker.feed("X" + "a" + "\u0301" * 10_000)

    assert chunker.remainder == ""
    assert chunker.finish() == []
    with pytest.raises(RuntimeError):
        chunker.feed("late")
