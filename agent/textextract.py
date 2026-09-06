"""Stdlib-only HTML to text/markdown extraction.

``web_fetch`` is a dumb pipe by design: it returns raw HTML to the guest
without any parsing, because a 500 KB page truncated to a small budget is
mostly tags. Extraction happens here, in the guest, using only
``html.parser`` from the standard library, so the host keeps not parsing
HTML and the rootfs gains no new dependency.

This module must import nothing outside the standard library.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import Literal
from urllib.parse import urljoin

# Elements whose content (including nested markup) is dropped entirely.
# ``head`` is included so its non-title children (meta, link, ...) vanish,
# but ``head`` itself is handled separately below so ``title`` survives.
_DROP_ELEMENTS = frozenset(
    {"script", "style", "noscript", "svg", "iframe", "nav", "footer", "aside", "form", "template"}
)

# Block elements that get paragraph-style spacing: a blank separator line
# when they start/end at a point where no content is pending.
_PARAGRAPH_BLOCKS = frozenset(
    {
        "p",
        "div",
        "section",
        "article",
        "main",
        "blockquote",
        "pre",
        "table",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
    }
)

# Block elements that only force a line break, without forcing a blank
# separator line (list items and table rows read better tightly packed).
_TIGHT_BLOCKS = frozenset({"li", "ul", "ol", "tr"})

_TABLE_CELLS = frozenset({"td", "th"})

_HEADING_LEVELS = {f"h{n}": n for n in range(1, 7)}

_WHITESPACE_RE = re.compile(r"[ \t\n\r\f\v]+")
_BLANK_LINES_RE = re.compile(r"\n{3,}")
_TRAILING_SPACE_RE = re.compile(r"[ \t]+\n")
_TAG_RE = re.compile(r"<[^>]*>")


class _Extractor(HTMLParser):
    """Walks the HTML tree, emitting a flat list of output lines."""

    def __init__(self, mode: Literal["text", "markdown"], base_url: str | None) -> None:
        super().__init__(convert_charrefs=True)
        self.mode = mode
        self.base_url = base_url
        self.lines: list[str] = []
        self._current: list[str] = []
        self._list_depth = 0
        # Stack of element names currently open, innermost last.
        self._stack: list[str] = []
        # Stack of drop-element names currently suppressing output.
        self._drop_stack: list[str] = []
        self._pre_depth = 0
        self._title: str | None = None
        self._in_title = False
        self._link_href: str | None = None
        # Accumulated raw text for the current pending link, so we can
        # compare it against the href.
        self._pending_link_chunks: list[str] | None = None

    # -- line buffer management -------------------------------------------

    def _flush_line(self) -> None:
        self.lines.append("".join(self._current))
        self._current = []

    def _break(self, blank: bool) -> None:
        """End the current line.

        If real (non-whitespace) content is pending, flush it as a line.
        Otherwise, only insert a blank separator line when ``blank`` is
        true -- callers pass ``False`` for tightly-packed constructs (list
        items, table rows) so consecutive items don't get double-spaced.
        """
        if self._current:
            content = "".join(self._current)
            self._current = []
            if content.strip() != "":
                self.lines.append(content)
                return
        if blank:
            self.lines.append("")

    def _emit(self, text: str) -> None:
        if text == "":
            return
        self._current.append(text)

    @staticmethod
    def _append_collapsed(target: list[str], text: str) -> None:
        """Append collapsed whitespace text, skipping insignificant runs.

        A text node that collapses to a single space is formatting
        whitespace between tags (e.g. pretty-printed markup); it should not
        surface as a leading space at the start of a line/link, nor
        duplicate a space already present.
        """
        if text == " ":
            if not target:
                return
            if target[-1].endswith((" ", "\n")):
                return
        target.append(text)

    # -- HTMLParser overrides -----------------------------------------------

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._drop_stack:
            if tag in _DROP_ELEMENTS:
                self._drop_stack.append(tag)
            return
        if tag in _DROP_ELEMENTS:
            self._drop_stack.append(tag)
            return
        if tag == "head":
            self._stack.append(tag)
            return
        if tag == "title":
            self._in_title = True
            return

        attr_dict = {k: v for k, v in attrs}

        if tag == "br":
            self._break(True)
            return
        if tag == "hr":
            self._break(True)
            if self.mode == "markdown":
                self._current.append("---")
                self._flush_line()
            return
        if tag in _HEADING_LEVELS:
            self._break(True)
            if self.mode == "markdown":
                self._emit("#" * _HEADING_LEVELS[tag] + " ")
            self._stack.append(tag)
            return
        if tag in ("ul", "ol"):
            self._list_depth += 1
            self._stack.append(tag)
            return
        if tag == "li":
            self._break(False)
            indent = "  " * max(self._list_depth - 1, 0)
            self._emit(indent + "- ")
            self._stack.append(tag)
            return
        if tag == "pre":
            self._break(True)
            if self.mode == "markdown":
                self._current.append("```")
                self._flush_line()
            self._pre_depth += 1
            self._stack.append(tag)
            return
        if tag == "code":
            if self._pre_depth == 0 and self.mode == "markdown":
                self._emit("`")
            self._stack.append(tag)
            return
        if tag == "a":
            self._link_href = attr_dict.get("href")
            self._pending_link_chunks = []
            self._stack.append(tag)
            return
        if tag == "img":
            self._handle_img(attr_dict)
            return
        if tag == "tr":
            self._break(False)
            self._stack.append(tag)
            return
        if tag in _TABLE_CELLS:
            if self._current and "".join(self._current).strip() != "":
                self._emit(" | ")
            self._stack.append(tag)
            return
        if tag in _PARAGRAPH_BLOCKS:
            self._break(True)
            self._stack.append(tag)
            return
        # Unknown / inline element: no special handling.
        self._stack.append(tag)

    def _handle_img(self, attr_dict: dict[str, str | None]) -> None:
        alt = attr_dict.get("alt") or ""
        src = attr_dict.get("src") or ""
        if self.mode == "markdown":
            if alt and src:
                self._emit(f"![{alt}]({self._resolve(src)})")
        else:
            if alt:
                self._emit(alt)

    def _resolve(self, href: str) -> str:
        if self.base_url:
            return urljoin(self.base_url, href)
        return href

    def handle_endtag(self, tag: str) -> None:
        if self._drop_stack:
            if self._drop_stack[-1] == tag:
                self._drop_stack.pop()
            return
        if tag == "head":
            if self._stack and self._stack[-1] == "head":
                self._stack.pop()
            return
        if tag == "title":
            self._in_title = False
            return
        if tag == "a":
            self._close_link()
            if self._stack and self._stack[-1] == "a":
                self._stack.pop()
            return
        if tag == "code":
            if self._pre_depth == 0 and self.mode == "markdown":
                self._emit("`")
            if self._stack and self._stack[-1] == "code":
                self._stack.pop()
            return
        if tag == "pre":
            self._pre_depth = max(self._pre_depth - 1, 0)
            self._break(True)
            if self.mode == "markdown":
                self._current.append("```")
                self._flush_line()
            if self._stack and self._stack[-1] == "pre":
                self._stack.pop()
            return
        if tag in ("ul", "ol"):
            self._list_depth = max(self._list_depth - 1, 0)
            self._break(False)
            if self._stack and self._stack[-1] == tag:
                self._stack.pop()
            return
        if tag in _HEADING_LEVELS or tag in _PARAGRAPH_BLOCKS:
            self._break(True)
            if self._stack and self._stack[-1] == tag:
                self._stack.pop()
            return
        if tag in _TIGHT_BLOCKS:
            self._break(False)
            if self._stack and self._stack[-1] == tag:
                self._stack.pop()
            return
        if self._stack and self._stack[-1] == tag:
            self._stack.pop()

    def _close_link(self) -> None:
        href = self._link_href
        chunks = self._pending_link_chunks or []
        link_text = "".join(chunks)
        self._link_href = None
        self._pending_link_chunks = None

        if not href or href.strip() == "" or href.strip().lower().startswith("javascript:"):
            self._emit(link_text)
            return

        resolved = self._resolve(href)
        stripped_text = link_text.strip()
        if stripped_text == "":
            self._emit(f"[{resolved}]({resolved})" if self.mode == "markdown" else resolved)
            return
        if stripped_text == href or stripped_text == resolved:
            self._emit(resolved)
            return

        if self.mode == "markdown":
            self._emit(f"[{link_text}]({resolved})")
        else:
            self._emit(f"{link_text} ({resolved})")

    def handle_data(self, data: str) -> None:
        if self._drop_stack:
            return
        if self._in_title:
            self._title = data if self._title is None else self._title + data
            return
        if self._pre_depth > 0:
            if self._pending_link_chunks is not None:
                self._pending_link_chunks.append(data)
            else:
                self._emit(data)
            return

        text = _WHITESPACE_RE.sub(" ", data)
        if self._pending_link_chunks is not None:
            self._append_collapsed(self._pending_link_chunks, text)
        else:
            self._append_collapsed(self._current, text)

    def result_lines(self) -> tuple[list[str], str | None]:
        if self._current:
            self._flush_line()
        title = self._title.strip() if self._title is not None else None
        return self.lines, (title or None)


def _regex_fallback(html: str) -> str:
    """Best-effort extraction used when the real parser can't cope."""
    without_scripts = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html)
    stripped = _TAG_RE.sub(" ", without_scripts)
    import html as _html_module

    unescaped = _html_module.unescape(stripped)
    collapsed = _WHITESPACE_RE.sub(" ", unescaped).strip()
    return collapsed


def extract(
    html: str, mode: Literal["text", "markdown"] = "text", *, base_url: str | None = None
) -> str:
    """Extract readable text or markdown from an HTML document.

    Never raises: malformed or pathological input falls back to a regex
    tag-strip. ``mode`` selects plain text (default) or a lightweight
    markdown rendering; ``base_url``, when given, resolves relative
    links/images via ``urllib.parse.urljoin``.
    """
    try:
        parser = _Extractor(mode, base_url)
        parser.feed(html)
        parser.close()
        lines, title = parser.result_lines()
    except RecursionError:
        return _finalize(_regex_fallback(html))
    except Exception:
        return _finalize(_regex_fallback(html))

    body = "\n".join(lines)
    if title:
        prefix = f"# {title}" if mode == "markdown" else title
        body = prefix + "\n\n" + body
    return _finalize(body)


def _finalize(text: str) -> str:
    text = _TRAILING_SPACE_RE.sub("\n", text)
    text = text.rstrip(" \t")
    text = _BLANK_LINES_RE.sub("\n\n", text)
    return text.strip("\n")
