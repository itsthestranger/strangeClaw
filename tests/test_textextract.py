"""Golden and property tests for agent.textextract."""

from __future__ import annotations

import ast
import random
import sys
import time

from agent.textextract import extract

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

BLOG = """<html><head><title>My Blog Post</title><style>.x{color:red}</style></head>
<body>
<h1>Welcome</h1>
<p>This is a <b>paragraph</b> with a <a href="/about">link to about</a> and some text.</p>
<p>Check out <a href="https://example.com">https://example.com</a> directly.</p>
<img src="/img/pic.png" alt="A cool picture">
<p>Bye now.</p>
</body></html>"""

DOCS = """<html><head><title>Docs</title></head>
<body>
<h2>Overview</h2>
<p>Some intro text.</p>
<table>
<tr><th>Name</th><th>Type</th></tr>
<tr><td>foo</td><td>str</td></tr>
<tr><td>bar</td><td>int</td></tr>
</table>
<ul>
<li>Top one
  <ul>
    <li>Nested one</li>
    <li>Nested two</li>
  </ul>
</li>
<li>Top two</li>
</ul>
</body></html>"""

JS_HEAVY = """<html><head><title>App</title>
<script>var x = 1; document.write("<p>hi</p>");</script>
<style>body { margin: 0; }</style>
</head>
<body>
<nav><a href="/">Home</a> | <a href="/about">About</a></nav>
<main>
<h1>Real Content</h1>
<p>This paragraph matters.</p>
</main>
<aside>Related links over here</aside>
<footer>Copyright 2024</footer>
<noscript>Enable JS please</noscript>
<form><input type="text"><button>Go</button></form>
</body></html>"""

PRE_CODE = """<html><head><title>Snippets</title></head>
<body>
<p>Use <code>foo()</code> like this:</p>
<pre><code>def foo():
    return 1

foo()</code></pre>
<p>Done.</p>
</body></html>"""

MALFORMED = (
    "<html><body>"
    "<p>Unclosed paragraph <b>bold text<div>Next block</body></html>"
    "<p>Stray < sign here</p>"
    "<p>5 < 10 is true</p>"
    '<p>Attr with tag <a href="foo<bar">weird link</a></p>'
    "<p>Truncated mid-tag <spa"
)

FIXTURES = [BLOG, DOCS, JS_HEAVY, PRE_CODE, MALFORMED]


# ---------------------------------------------------------------------------
# Golden tests: blog post
# ---------------------------------------------------------------------------


def test_blog_text_mode() -> None:
    expected = (
        "My Blog Post\n\n"
        "Welcome\n\n"
        "This is a paragraph with a link to about (/about) and some text.\n\n"
        "Check out https://example.com directly.\n"
        "A cool picture\n"
        "Bye now."
    )
    assert extract(BLOG, "text") == expected


def test_blog_markdown_mode() -> None:
    expected = (
        "# My Blog Post\n\n"
        "# Welcome\n\n"
        "This is a paragraph with a [link to about](/about) and some text.\n\n"
        "Check out https://example.com directly.\n"
        "![A cool picture](/img/pic.png)\n"
        "Bye now."
    )
    assert extract(BLOG, "markdown") == expected


def test_blog_text_mode_with_base_url() -> None:
    expected = (
        "My Blog Post\n\n"
        "Welcome\n\n"
        "This is a paragraph with a link to about "
        "(https://blog.example.com/about) and some text.\n\n"
        "Check out https://example.com directly.\n"
        "A cool picture\n"
        "Bye now."
    )
    assert extract(BLOG, "text", base_url="https://blog.example.com/posts/1") == expected


def test_blog_markdown_mode_with_base_url() -> None:
    expected = (
        "# My Blog Post\n\n"
        "# Welcome\n\n"
        "This is a paragraph with a [link to about]"
        "(https://blog.example.com/about) and some text.\n\n"
        "Check out https://example.com directly.\n"
        "![A cool picture](https://blog.example.com/img/pic.png)\n"
        "Bye now."
    )
    assert extract(BLOG, "markdown", base_url="https://blog.example.com/posts/1") == expected


# ---------------------------------------------------------------------------
# Golden tests: docs page with table + nested lists
# ---------------------------------------------------------------------------


def test_docs_text_mode() -> None:
    expected = (
        "Docs\n\n"
        "Overview\n\n"
        "Some intro text.\n\n"
        "Name | Type\n"
        "foo | str\n"
        "bar | int\n\n"
        "- Top one\n"
        "  - Nested one\n"
        "  - Nested two\n"
        "- Top two"
    )
    assert extract(DOCS, "text") == expected


def test_docs_markdown_mode() -> None:
    expected = (
        "# Docs\n\n"
        "## Overview\n\n"
        "Some intro text.\n\n"
        "Name | Type\n"
        "foo | str\n"
        "bar | int\n\n"
        "- Top one\n"
        "  - Nested one\n"
        "  - Nested two\n"
        "- Top two"
    )
    assert extract(DOCS, "markdown") == expected


# ---------------------------------------------------------------------------
# Golden tests: JS-heavy page (script/style/noscript/nav/footer/aside/form vanish)
# ---------------------------------------------------------------------------


def test_js_heavy_text_mode_drops_boilerplate() -> None:
    expected = "App\n\nReal Content\n\nThis paragraph matters."
    result = extract(JS_HEAVY, "text")
    assert result == expected
    assert "document.write" not in result
    assert "margin" not in result
    assert "Home" not in result
    assert "Related links" not in result
    assert "Copyright" not in result
    assert "Enable JS" not in result


def test_js_heavy_markdown_mode_drops_boilerplate() -> None:
    expected = "# App\n\n# Real Content\n\nThis paragraph matters."
    assert extract(JS_HEAVY, "markdown") == expected


# ---------------------------------------------------------------------------
# Golden tests: pre/code (whitespace preserved, fences, inline code)
# ---------------------------------------------------------------------------


def test_pre_code_text_mode() -> None:
    expected = "Snippets\n\nUse foo() like this:\n\ndef foo():\n    return 1\n\nfoo()\n\nDone."
    assert extract(PRE_CODE, "text") == expected


def test_pre_code_markdown_mode() -> None:
    expected = (
        "# Snippets\n\n"
        "Use `foo()` like this:\n\n"
        "```\n"
        "def foo():\n"
        "    return 1\n\n"
        "foo()\n"
        "```\n\n"
        "Done."
    )
    assert extract(PRE_CODE, "markdown") == expected


# ---------------------------------------------------------------------------
# Golden tests: malformed HTML never raises and degrades sensibly
# ---------------------------------------------------------------------------


def test_malformed_text_mode() -> None:
    expected = (
        "Unclosed paragraph bold text\n"
        "Next block\n"
        "Stray < sign here\n\n"
        "5 < 10 is true\n\n"
        "Attr with tag weird link (foo<bar)\n\n"
        "Truncated mid-tag"
    )
    assert extract(MALFORMED, "text") == expected


def test_malformed_markdown_mode() -> None:
    expected = (
        "Unclosed paragraph bold text\n"
        "Next block\n"
        "Stray < sign here\n\n"
        "5 < 10 is true\n\n"
        "Attr with tag [weird link](foo<bar)\n\n"
        "Truncated mid-tag"
    )
    assert extract(MALFORMED, "markdown") == expected


# ---------------------------------------------------------------------------
# Link/href resolution rules
# ---------------------------------------------------------------------------


def test_href_resolution_relative_absolute_and_protocol_relative() -> None:
    html = (
        '<p><a href="/rel/path">Relative</a></p>'
        '<p><a href="https://other.com/abs">Absolute</a></p>'
        '<p><a href="//cdn.example.com/x.js">Protocol relative</a></p>'
    )
    expected = (
        "Relative (https://example.com/rel/path)\n\n"
        "Absolute (https://other.com/abs)\n\n"
        "Protocol relative (https://cdn.example.com/x.js)"
    )
    assert extract(html, "text", base_url="https://example.com/base/page") == expected


def test_href_left_as_is_without_base_url() -> None:
    html = '<p><a href="/rel/path">Relative</a></p>'
    assert extract(html, "text") == "Relative (/rel/path)"


def test_javascript_href_skipped() -> None:
    html = '<p><a href="javascript:alert(1)">Click me</a></p>'
    assert extract(html, "text") == "Click me"
    assert extract(html, "markdown") == "Click me"


def test_empty_href_skipped() -> None:
    html = '<p><a href="">Empty href</a></p>'
    assert extract(html, "text") == "Empty href"


def test_link_text_equal_to_href_emitted_once() -> None:
    # Spec: "If link text equals the href, emit the href once" -- plain,
    # in both modes, rather than wrapping it in markdown link syntax.
    html = '<p><a href="https://example.com">https://example.com</a></p>'
    assert extract(html, "text") == "https://example.com"
    assert extract(html, "markdown") == "https://example.com"


# ---------------------------------------------------------------------------
# Entities and whitespace collapse
# ---------------------------------------------------------------------------


def test_entities_are_unescaped() -> None:
    html = "<p>Entities: &amp; &lt; &gt; &quot; &#39;</p>"
    assert extract(html, "text") == "Entities: & < > \" '"


def test_blank_line_runs_collapse_to_two() -> None:
    html = "<p>First</p>" + "<div></div>" * 5 + "<p>Second</p>"
    result = extract(html, "text")
    assert "\n\n\n" not in result
    assert result == "First\n\nSecond"


def test_whitespace_inside_text_collapses_to_single_space() -> None:
    html = "<p>Lots   of\n\n   internal\t\twhitespace</p>"
    assert extract(html, "text") == "Lots of internal whitespace"


# ---------------------------------------------------------------------------
# Never raises: fuzzing
# ---------------------------------------------------------------------------


def test_never_raises_on_random_bytes() -> None:
    rng = random.Random(1234)
    for _ in range(200):
        length = rng.randint(0, 500)
        raw = bytes(rng.randrange(0, 256) for _ in range(length))
        candidate = raw.decode("utf-8", errors="replace")
        for mode in ("text", "markdown"):
            result = extract(candidate, mode)
            assert isinstance(result, str)


def test_never_raises_on_mutated_fixtures() -> None:
    rng = random.Random(5678)
    for _ in range(50):
        base = rng.choice(FIXTURES)
        mutated = _mutate(base, rng)
        for mode in ("text", "markdown"):
            result = extract(mutated, mode)
            assert isinstance(result, str)


def _mutate(html: str, rng: random.Random) -> str:
    """Apply one random slice/duplicate/insert-``<`` mutation to ``html``."""
    if not html:
        return html
    choice = rng.randrange(3)
    if choice == 0:
        # Slice: truncate at a random point.
        cut = rng.randint(0, len(html))
        return html[:cut]
    if choice == 1:
        # Duplicate: repeat a random chunk in place.
        start = rng.randint(0, len(html) - 1)
        end = rng.randint(start, len(html))
        chunk = html[start:end]
        return html[:end] + chunk + html[end:]
    # Insert a stray "<" at a random position.
    pos = rng.randint(0, len(html))
    return html[:pos] + "<" + html[pos:]


# ---------------------------------------------------------------------------
# Performance
# ---------------------------------------------------------------------------


def test_extraction_of_500kb_document_is_fast() -> None:
    big = DOCS
    while len(big.encode("utf-8")) < 500_000:
        big += DOCS

    start = time.perf_counter()
    result = extract(big, "text")
    elapsed = time.perf_counter() - start

    assert isinstance(result, str)
    # Generous bound to avoid CI flakiness; real-world runs land well under
    # 200ms for 500KB of realistic HTML.
    assert elapsed < 1.0, f"extraction of 500KB took {elapsed:.3f}s (expected < 1.0s)"


# ---------------------------------------------------------------------------
# Module hygiene: stdlib-only imports
# ---------------------------------------------------------------------------


def test_module_imports_only_stdlib() -> None:
    module_path = sys.modules[extract.__module__].__file__
    assert module_path is not None
    with open(module_path, encoding="utf-8") as fh:
        source = fh.read()

    tree = ast.parse(source, filename=module_path)
    imported_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_names.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module is not None and node.level == 0:
                imported_names.add(node.module.split(".")[0])

    assert imported_names, "expected at least one import to check"
    for name in imported_names:
        assert name in sys.stdlib_module_names, f"non-stdlib import: {name}"
