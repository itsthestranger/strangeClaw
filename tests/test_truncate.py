"""Tests for the line- and byte-aware truncation helpers."""

from __future__ import annotations

import pytest

from agent.truncate import (
    format_size,
    truncate_head,
    truncate_head_tail,
    truncate_tail,
)


def _numbered_lines(count: int) -> str:
    return "".join(f"line {index}\n" for index in range(1, count + 1))


def test_short_text_passes_through_untouched() -> None:
    text = "one\ntwo\nthree\n"

    result = truncate_head(text, max_lines=10, max_bytes=1000)

    assert result.text == text
    assert result.truncated is False
    assert result.notice is None
    assert result.omitted_lines == 0
    assert result.omitted_bytes == 0
    assert result.total_lines == 3
    assert result.total_bytes == len(text)


def test_empty_text_is_never_truncated() -> None:
    for result in (
        truncate_head("", max_lines=1, max_bytes=1),
        truncate_tail("", max_lines=1, max_bytes=1),
        truncate_head_tail("", max_chars=1),
    ):
        assert result.text == ""
        assert result.truncated is False
        assert result.notice is None


def test_head_stops_at_the_line_limit_and_names_the_next_window() -> None:
    text = _numbered_lines(8412)

    result = truncate_head(
        text, max_lines=2000, max_bytes=10_000_000, source_path="/output/.logs/t-1.out"
    )

    assert result.notice == (
        "[Showing lines 1-2000 of 8412. Full output: /output/.logs/t-1.out — "
        "use: sed -n '2001,4000p' /output/.logs/t-1.out]"
    )
    assert result.text.startswith("line 1\n")
    assert result.text.endswith(result.notice)
    assert "line 2000\n" in result.text
    assert "line 2001\n" not in result.text
    assert result.total_lines == 8412
    assert result.omitted_lines == 6412


def test_head_stops_at_the_byte_limit_on_a_line_boundary() -> None:
    text = _numbered_lines(1000)

    result = truncate_head(text, max_lines=10_000, max_bytes=100)

    assert result.truncated is True
    assert result.omitted_bytes == result.total_bytes - len(
        result.text[: result.text.index("[Showing")].encode("utf-8")
    )
    body = result.text[: result.text.index("[Showing")]
    # Cut on a line boundary: every kept line is whole.
    assert body.endswith("\n")
    assert len(body.encode("utf-8")) <= 100


def test_head_notice_without_a_path_still_states_the_omission() -> None:
    result = truncate_head(_numbered_lines(50), max_lines=10, max_bytes=10_000)

    assert result.notice == "[Showing lines 1-10 of 50; 40 lines omitted.]"


def test_tail_keeps_the_end_and_points_at_the_previous_window() -> None:
    text = _numbered_lines(8412)

    result = truncate_tail(
        text, max_lines=2000, max_bytes=10_000_000, source_path="/output/.logs/t-1.out"
    )

    assert result.notice == (
        "[Showing lines 6413-8412 of 8412. Full output: /output/.logs/t-1.out — "
        "use: sed -n '4413,6412p' /output/.logs/t-1.out]"
    )
    assert result.text.startswith(result.notice)
    assert result.text.endswith("line 8412\n")
    assert result.omitted_lines == 6412


def test_single_oversized_line_is_cut_inside_the_line_with_a_retrieval_hint() -> None:
    """The one documented case where a cut does not land on a line boundary."""
    text = _numbered_lines(41) + "z" * 1_258_291 + "\n"

    result = truncate_tail(text, max_lines=2000, max_bytes=51200, source_path="/p.out")

    assert result.notice == (
        "[Line 42 is 1.2MB, exceeds 50.0KB limit. Use: sed -n '42p' /p.out | tail -c 51200]"
    )
    body = result.text[len(result.notice) + 1 :]
    assert len(body.encode("utf-8")) <= 51200
    assert result.total_lines == 42
    assert result.omitted_lines == 41


def test_head_of_a_single_oversized_line_reports_the_head_extractor() -> None:
    result = truncate_head("q" * 200_000, max_lines=10, max_bytes=51200, source_path="/p.out")

    assert result.notice == (
        "[Line 1 is 195.3KB, exceeds 50.0KB limit. Use: sed -n '1p' /p.out | head -c 51200]"
    )


def test_oversized_line_notice_without_a_path_reports_what_is_shown() -> None:
    result = truncate_head("q" * 200_000, max_lines=10, max_bytes=51200)

    assert result.notice == ("[Line 1 is 195.3KB, exceeds 50.0KB limit. Showing the first 50.0KB.]")


@pytest.mark.parametrize("max_bytes", list(range(60, 72)))
def test_head_cut_inside_a_multibyte_line_stays_valid_utf8(max_bytes: int) -> None:
    """A byte cut that lands mid-character must walk back, not emit a lone byte."""
    # Each snowman is 3 bytes, so most cut positions fall inside a character.
    text = "☃" * 100

    result = truncate_head(text, max_lines=10, max_bytes=max_bytes)

    # The separator newline before the notice is added by the renderer, not kept
    # from the input, so it is not part of the truncated body.
    body = result.text[: result.text.index("[Line 1")].removesuffix("\n")
    raw = body.encode("utf-8")
    assert len(raw) <= max_bytes
    # Decoding strictly is the proof: an invalid cut would raise here.
    assert raw.decode("utf-8", errors="strict") == body
    assert set(body) <= {"☃"}


@pytest.mark.parametrize("max_bytes", list(range(60, 72)))
def test_tail_cut_inside_a_multibyte_line_stays_valid_utf8(max_bytes: int) -> None:
    text = "☃" * 100

    result = truncate_tail(text, max_lines=10, max_bytes=max_bytes)

    body = result.text[len(result.notice or "") + 1 :]
    raw = body.encode("utf-8")
    assert len(raw) <= max_bytes
    assert raw.decode("utf-8", errors="strict") == body
    assert set(body) <= {"☃"}


def test_head_tail_keeps_both_ends_and_reports_the_middle() -> None:
    text = "y" * 120_000

    result = truncate_head_tail(text, max_chars=8000, source_path="/p.out")

    assert result.notice == (
        "[Showing first 4000 and last 4000 of 120000 chars; 112000 omitted. Full output: /p.out]"
    )
    assert result.text.startswith("y" * 4000)
    assert result.text.endswith("y" * 4000)
    assert result.notice in result.text
    assert result.total_bytes == 120_000
    assert result.omitted_bytes == 112_000


def test_head_tail_keeps_the_error_at_the_end() -> None:
    """Errors live at the end, which is why shell output is not head-only."""
    text = "start\n" + "noise\n" * 5000 + "FATAL: build failed\n"

    result = truncate_head_tail(text, max_chars=200)

    assert result.text.startswith("start\n")
    assert result.text.endswith("FATAL: build failed\n")
    assert result.truncated is True


def test_head_tail_snaps_each_half_to_a_line_boundary() -> None:
    text = _numbered_lines(2000)

    result = truncate_head_tail(text, max_chars=200)

    head, _, tail = result.text.partition(result.notice or "")
    assert head.endswith("\n")
    assert tail.startswith("\n")
    assert tail.endswith("line 2000\n")
    # No half-written "line 12" style fragment survives the cut.
    for chunk in (head, tail.lstrip("\n")):
        for line in chunk.splitlines():
            assert line.startswith("line ")


def test_head_tail_of_multibyte_text_decodes_strictly() -> None:
    text = "☃é中" * 5000

    result = truncate_head_tail(text, max_chars=101)

    assert result.text.encode("utf-8").decode("utf-8", errors="strict") == result.text


@pytest.mark.parametrize(
    ("num_bytes", "expected"),
    [(0, "0B"), (512, "512B"), (1024, "1.0KB"), (51200, "50.0KB"), (1_258_291, "1.2MB")],
)
def test_format_size_renders_the_units_the_notices_quote(num_bytes: int, expected: str) -> None:
    assert format_size(num_bytes) == expected


@pytest.mark.parametrize("kwargs", [{"max_lines": 0}, {"max_bytes": 0}])
def test_limits_must_be_positive(kwargs: dict[str, int]) -> None:
    with pytest.raises(ValueError):
        truncate_head(
            "x", max_lines=kwargs.get("max_lines", 5), max_bytes=kwargs.get("max_bytes", 5)
        )
    with pytest.raises(ValueError):
        truncate_tail(
            "x", max_lines=kwargs.get("max_lines", 5), max_bytes=kwargs.get("max_bytes", 5)
        )


def test_head_tail_max_chars_must_be_positive() -> None:
    with pytest.raises(ValueError):
        truncate_head_tail("x", max_chars=0)
