"""Line- and byte-aware truncation of tool output, with retrieval notices.

Truncation that only says "…[truncated N chars]…" tells the model that it lost
something but not what, and gives it no way to get the rest back. Every function
here returns a :class:`TruncationResult` whose ``notice`` states what was cut and
names a concrete command that retrieves it, and whose ``text`` already carries
that notice in the right position (appended for a head cut, prepended for a tail
cut, spliced into the middle for a head+tail cut) so callers can hand ``text``
straight to the model.

Two limits are enforced together: a line count and a byte count. A cut always
lands on a line boundary, with one documented exception — a *single* line that
does not fit the byte budget on its own is cut mid-line, because the alternative
is returning nothing at all. That cut walks back off UTF-8 continuation bytes so
the result is always valid UTF-8; `TruncationResult.text` decodes strictly.
"""

from __future__ import annotations

from dataclasses import dataclass

# pi's harness truncates at 2000 lines / 50 KB; the same pair is a sane default
# for a build log or a test run without being large enough to eat the context
# budget on its own.
DEFAULT_MAX_LINES = 2000
DEFAULT_MAX_BYTES = 50 * 1024


@dataclass(frozen=True, slots=True)
class TruncationResult:
    """Outcome of one truncation.

    ``text`` is the model-facing rendering with ``notice`` already embedded;
    ``notice`` is that same notice on its own, or ``None`` when nothing was cut.
    The counters describe the *input*, so ``total_lines``/``total_bytes`` are the
    honest totals even when only a window of them is shown.
    """

    text: str
    truncated: bool
    omitted_lines: int
    omitted_bytes: int
    total_lines: int
    total_bytes: int
    notice: str | None


def truncate_head(
    text: str,
    *,
    max_lines: int = DEFAULT_MAX_LINES,
    max_bytes: int = DEFAULT_MAX_BYTES,
    source_path: str | None = None,
) -> TruncationResult:
    """Keep the beginning of ``text`` within both limits, with a notice appended."""
    _check_limits(max_lines=max_lines, max_bytes=max_bytes)
    lines = _split_lines(text)
    total_lines = len(lines)
    total_bytes = _byte_len(text)
    if total_lines <= max_lines and total_bytes <= max_bytes:
        return _untruncated(text, total_lines=total_lines, total_bytes=total_bytes)

    kept: list[str] = []
    kept_bytes = 0
    oversized_line: int | None = None
    for index, line in enumerate(lines):
        if len(kept) >= max_lines:
            break
        line_bytes = _byte_len(line)
        if kept_bytes + line_bytes > max_bytes:
            if not kept:
                # Documented exception: the first line alone busts the byte
                # budget, so cut inside it rather than return nothing.
                piece = _utf8_prefix(line, max_bytes)
                kept.append(piece)
                kept_bytes = _byte_len(piece)
                oversized_line = index + 1
            break
        kept.append(line)
        kept_bytes += line_bytes

    shown = "".join(kept)
    shown_lines = len(kept)
    if oversized_line is not None:
        notice = _oversized_line_notice(
            line_number=oversized_line,
            line_bytes=_byte_len(lines[oversized_line - 1]),
            max_bytes=max_bytes,
            kept_bytes=kept_bytes,
            source_path=source_path,
            from_end=False,
        )
        omitted_lines = total_lines - shown_lines
    else:
        notice = _head_range_notice(
            shown_lines=shown_lines,
            total_lines=total_lines,
            max_lines=max_lines,
            source_path=source_path,
        )
        omitted_lines = total_lines - shown_lines

    body = shown if shown.endswith("\n") or not shown else f"{shown}\n"
    return TruncationResult(
        text=f"{body}{notice}",
        truncated=True,
        omitted_lines=omitted_lines,
        omitted_bytes=total_bytes - kept_bytes,
        total_lines=total_lines,
        total_bytes=total_bytes,
        notice=notice,
    )


def truncate_tail(
    text: str,
    *,
    max_lines: int = DEFAULT_MAX_LINES,
    max_bytes: int = DEFAULT_MAX_BYTES,
    source_path: str | None = None,
) -> TruncationResult:
    """Keep the end of ``text`` within both limits, with a notice prepended."""
    _check_limits(max_lines=max_lines, max_bytes=max_bytes)
    lines = _split_lines(text)
    total_lines = len(lines)
    total_bytes = _byte_len(text)
    if total_lines <= max_lines and total_bytes <= max_bytes:
        return _untruncated(text, total_lines=total_lines, total_bytes=total_bytes)

    kept: list[str] = []
    kept_bytes = 0
    oversized_line: int | None = None
    for offset, line in enumerate(reversed(lines)):
        if len(kept) >= max_lines:
            break
        line_bytes = _byte_len(line)
        if kept_bytes + line_bytes > max_bytes:
            if not kept:
                # Same documented exception as the head case, at the other end:
                # errors live at the end, so the tail of the line is what matters.
                piece = _utf8_suffix(line, max_bytes)
                kept.append(piece)
                kept_bytes = _byte_len(piece)
                oversized_line = total_lines - offset
            break
        kept.append(line)
        kept_bytes += line_bytes

    kept.reverse()
    shown = "".join(kept)
    shown_lines = len(kept)
    if oversized_line is not None:
        notice = _oversized_line_notice(
            line_number=oversized_line,
            line_bytes=_byte_len(lines[oversized_line - 1]),
            max_bytes=max_bytes,
            kept_bytes=kept_bytes,
            source_path=source_path,
            from_end=True,
        )
    else:
        notice = _tail_range_notice(
            shown_lines=shown_lines,
            total_lines=total_lines,
            max_lines=max_lines,
            source_path=source_path,
        )

    return TruncationResult(
        text=f"{notice}\n{shown}",
        truncated=True,
        omitted_lines=total_lines - shown_lines,
        omitted_bytes=total_bytes - kept_bytes,
        total_lines=total_lines,
        total_bytes=total_bytes,
        notice=notice,
    )


def truncate_head_tail(
    text: str,
    *,
    max_chars: int,
    source_path: str | None = None,
) -> TruncationResult:
    """Keep the head and the tail of ``text``, dropping the middle.

    This is the shape shell output wants: the command and its early progress are
    at the top, and the error that explains the exit code is at the bottom. The
    budget is split evenly and each half is pulled back to a line boundary when
    one is available, so the halves stay readable; slicing ``str`` (not
    ``bytes``) means neither cut can produce invalid UTF-8.
    """
    if max_chars < 1:
        raise ValueError("max_chars must be greater than zero.")
    total_lines = len(_split_lines(text))
    total_bytes = _byte_len(text)
    if len(text) <= max_chars:
        return _untruncated(text, total_lines=total_lines, total_bytes=total_bytes)

    head_budget = max_chars // 2
    tail_budget = max_chars - head_budget
    head = _snap_head_to_line(text[:head_budget]) if head_budget else ""
    tail = _snap_tail_to_line(text[len(text) - tail_budget :])

    omitted_chars = len(text) - len(head) - len(tail)
    notice = _head_tail_notice(
        head_chars=len(head),
        tail_chars=len(tail),
        total_chars=len(text),
        omitted_chars=omitted_chars,
        source_path=source_path,
    )
    prefix = head if head.endswith("\n") or not head else f"{head}\n"
    kept_lines = len(_split_lines(head)) + len(_split_lines(tail))
    return TruncationResult(
        text=f"{prefix}{notice}\n{tail}",
        truncated=True,
        omitted_lines=max(0, total_lines - kept_lines),
        omitted_bytes=total_bytes - _byte_len(head) - _byte_len(tail),
        total_lines=total_lines,
        total_bytes=total_bytes,
        notice=notice,
    )


def _untruncated(text: str, *, total_lines: int, total_bytes: int) -> TruncationResult:
    return TruncationResult(
        text=text,
        truncated=False,
        omitted_lines=0,
        omitted_bytes=0,
        total_lines=total_lines,
        total_bytes=total_bytes,
        notice=None,
    )


def _check_limits(*, max_lines: int, max_bytes: int) -> None:
    if max_lines < 1:
        raise ValueError("max_lines must be greater than zero.")
    if max_bytes < 1:
        raise ValueError("max_bytes must be greater than zero.")


def _split_lines(text: str) -> list[str]:
    """Split into lines keeping their terminators, so joining is lossless."""
    return text.splitlines(keepends=True)


def _byte_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _utf8_prefix(text: str, max_bytes: int) -> str:
    """Longest prefix of ``text`` fitting ``max_bytes``, cut on a char boundary."""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    cut = max_bytes
    # 0b10xxxxxx is a UTF-8 continuation byte: if the first excluded byte is one,
    # the cut fell inside a multi-byte character, so walk it back.
    while cut > 0 and (raw[cut] & 0xC0) == 0x80:
        cut -= 1
    return raw[:cut].decode("utf-8", errors="strict")


def _utf8_suffix(text: str, max_bytes: int) -> str:
    """Longest suffix of ``text`` fitting ``max_bytes``, cut on a char boundary."""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    cut = len(raw) - max_bytes
    while cut < len(raw) and (raw[cut] & 0xC0) == 0x80:
        cut += 1
    return raw[cut:].decode("utf-8", errors="strict")


def _snap_head_to_line(head: str) -> str:
    """Trim a head slice back to its last complete line, when there is one."""
    newline = head.rfind("\n")
    if newline <= 0:
        return head
    return head[: newline + 1]


def _snap_tail_to_line(tail: str) -> str:
    """Trim a tail slice forward to its first complete line, when there is one."""
    newline = tail.find("\n")
    if newline == -1 or newline == len(tail) - 1:
        return tail
    return tail[newline + 1 :]


def _head_range_notice(
    *,
    shown_lines: int,
    total_lines: int,
    max_lines: int,
    source_path: str | None,
) -> str:
    if source_path is None:
        omitted = total_lines - shown_lines
        return f"[Showing lines 1-{shown_lines} of {total_lines}; {omitted} lines omitted.]"
    next_start = shown_lines + 1
    next_end = shown_lines + max_lines
    return (
        f"[Showing lines 1-{shown_lines} of {total_lines}. "
        f"Full output: {source_path} — "
        f"use: sed -n '{next_start},{next_end}p' {source_path}]"
    )


def _tail_range_notice(
    *,
    shown_lines: int,
    total_lines: int,
    max_lines: int,
    source_path: str | None,
) -> str:
    start = total_lines - shown_lines + 1
    if source_path is None:
        omitted = total_lines - shown_lines
        return f"[Showing lines {start}-{total_lines} of {total_lines}; {omitted} lines omitted.]"
    previous_start = max(1, start - max_lines)
    return (
        f"[Showing lines {start}-{total_lines} of {total_lines}. "
        f"Full output: {source_path} — "
        f"use: sed -n '{previous_start},{start - 1}p' {source_path}]"
    )


def _oversized_line_notice(
    *,
    line_number: int,
    line_bytes: int,
    max_bytes: int,
    kept_bytes: int,
    source_path: str | None,
    from_end: bool,
) -> str:
    head = (
        f"[Line {line_number} is {format_size(line_bytes)}, exceeds {format_size(max_bytes)} limit."
    )
    if source_path is None:
        edge = "last" if from_end else "first"
        return f"{head} Showing the {edge} {format_size(kept_bytes)}.]"
    extractor = "tail" if from_end else "head"
    return f"{head} Use: sed -n '{line_number}p' {source_path} | {extractor} -c {max_bytes}]"


def _head_tail_notice(
    *,
    head_chars: int,
    tail_chars: int,
    total_chars: int,
    omitted_chars: int,
    source_path: str | None,
) -> str:
    body = (
        f"[Showing first {head_chars} and last {tail_chars} of {total_chars} chars; "
        f"{omitted_chars} omitted."
    )
    if source_path is None:
        return f"{body}]"
    return f"{body} Full output: {source_path}]"


def format_size(num_bytes: int) -> str:
    """Render a byte count the way the notices quote limits (``50.0KB``)."""
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f}MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f}KB"
    return f"{num_bytes}B"
