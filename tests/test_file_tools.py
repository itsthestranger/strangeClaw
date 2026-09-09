"""Tests for the file capability tools: file_read, list_dir, file_write, file_edit.

The path policy itself is tested in `tests/test_files_paths.py`; what is tested
here is the tool layer on top of it — the observation envelopes, the argument
validation, the enable/disable surface, and the two properties the tools are
responsible for rather than the policy: that a write is atomic, and that a
refusal never turns into a host-path oracle.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from agent.files import FIRE_DEFAULT_ROOTS
from agent.llm_types import ToolCall
from agent.tools import (
    CAPABILITY_TOOL_NAMES,
    FILE_TOOL_NAMES,
    MAX_LIST_DIR_DEPTH,
    SHELL_SESSION_TOOL_NAMES,
    Tools,
    _atomic_write_bytes,
)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """The single allowed root every test works inside."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return workspace


def _tools(root: Path, **files: Any) -> Tools:
    """A `Tools` whose only allowed root is ``root``."""
    section: dict[str, Any] = {"allowed_roots": [str(root)]}
    section.update(files)
    return Tools(config={"mode": "yolo", "files": section}, output_dir=str(root))


def _run(tools: Tools, tool: str, **args: Any) -> tuple[int, dict[str, Any], str]:
    """Execute one call, returning ``(exit_code, unwrapped observation, stderr)``."""
    result = tools.execute(ToolCall(tool=tool, args=dict(args)))
    payload: dict[str, Any] = {}
    if result.stdout:
        prefix = "--- BEGIN DATA ---\n"
        suffix = "\n--- END DATA ---"
        assert result.stdout.startswith(prefix)
        assert result.stdout.endswith(suffix)
        loaded = json.loads(result.stdout[len(prefix) : -len(suffix)])
        assert isinstance(loaded, dict)
        payload = loaded
    return result.exit_code, payload, result.stderr


def _temp_leftovers(directory: Path) -> list[Path]:
    return [item for item in directory.iterdir() if item.name.startswith(".strangeclaw-write-")]


# --- registry, schema, and the enable/disable surface ---


def test_file_tools_are_registered_capability_tools() -> None:
    for name in FILE_TOOL_NAMES:
        assert name in CAPABILITY_TOOL_NAMES


def test_file_tools_are_enabled_by_default(root: Path) -> None:
    enabled = _tools(root).list_enabled()

    for name in FILE_TOOL_NAMES:
        assert name in enabled


def test_schema_exposes_the_eight_capability_tools(root: Path) -> None:
    names = {item["name"] for item in _tools(root).schema()}

    # The background-session tools are registered capabilities that default off
    # (one shared toggle, `tools.shell_sessions`), so the default schema is the
    # rest of the registry.
    assert names == set(CAPABILITY_TOOL_NAMES) - set(SHELL_SESSION_TOOL_NAMES)


def test_disabled_file_tools_are_absent_from_the_schema(root: Path) -> None:
    tools = Tools(
        config={
            "mode": "yolo",
            "files": {"allowed_roots": [str(root)]},
            "tools": {name: False for name in FILE_TOOL_NAMES},
        },
        output_dir=str(root),
    )

    names = {item["name"] for item in tools.schema()}

    assert names.isdisjoint(FILE_TOOL_NAMES)
    assert set(tools.list_enabled()).isdisjoint(FILE_TOOL_NAMES)


@pytest.mark.parametrize("name", FILE_TOOL_NAMES)
def test_disabled_file_tool_refuses_to_execute(root: Path, name: str) -> None:
    tools = Tools(
        config={
            "mode": "yolo",
            "files": {"allowed_roots": [str(root)]},
            "tools": {name: False},
        },
        output_dir=str(root),
    )

    result = tools.execute(ToolCall(tool=name, args={"path": str(root / "f.txt")}))

    assert result.exit_code == 1
    assert result.stderr == f"tool {name} is not enabled."


def test_file_tool_schema_parameters_all_have_descriptions(root: Path) -> None:
    for schema in _tools(root).schema():
        if schema["name"] not in FILE_TOOL_NAMES:
            continue
        for param, spec in schema["parameters"]["properties"].items():
            description = spec.get("description")
            assert isinstance(description, str) and description.strip(), (
                f"{schema['name']}.{param} has no description"
            )
        assert len(schema["description"].split()) <= 80


# --- mode and files-config resolution ---


def test_missing_mode_falls_back_to_the_conservative_fire_roots() -> None:
    """The Fire guest config carries no `mode` key, so absent means Fire."""
    tools = Tools(config={})

    files = tools.files_config
    assert files is not None
    assert [str(item) for item in files.allowed_roots] == list(FIRE_DEFAULT_ROOTS)


def test_yolo_mode_uses_the_session_outputs_dir_as_a_root(tmp_path: Path) -> None:
    outputs = tmp_path / "session-outputs"
    tools = Tools(config={"mode": "yolo"}, output_dir=str(outputs))

    files = tools.files_config
    assert files is not None
    assert outputs.resolve() in files.allowed_roots


def test_invalid_files_config_disables_the_file_tools_without_widening(root: Path) -> None:
    """A root allowlist the runtime cannot build removes the tools entirely."""
    tools = Tools(config={"mode": "yolo", "files": {"allowed_roots": ["relative/path"]}})

    assert tools.files_config is None
    assert set(tools.list_enabled()).isdisjoint(FILE_TOOL_NAMES)
    assert {item["name"] for item in tools.schema()}.isdisjoint(FILE_TOOL_NAMES)
    # Other tools are unaffected: a bad file root is not a reason to lose shell.
    assert "shell" in tools.list_enabled()
    del root


def test_a_tilde_root_disables_the_file_tools_rather_than_being_taken_literally() -> None:
    """`~` is expanded at config load; one that reaches the runtime is refused.

    Treating it as a directory named `~` would leave the tools enabled with an
    allowlist pointing at a directory the operator never meant, so the runtime
    drops them instead.
    """
    tools = Tools(config={"mode": "yolo", "files": {"allowed_roots": ["~/work"]}})

    assert tools.files_config is None
    assert set(tools.list_enabled()).isdisjoint(FILE_TOOL_NAMES)


# --- file_read ---


def test_file_read_returns_the_documented_envelope(root: Path) -> None:
    target = root / "note.txt"
    target.write_text("hello world", encoding="utf-8")

    code, payload, stderr = _run(_tools(root), "file_read", path=str(target))

    assert (code, stderr) == (0, "")
    assert payload == {
        "path": str(target),
        "offset": 0,
        "chars_returned": 11,
        "total_chars": 11,
        "has_more": False,
        "content": "hello world",
    }


def test_file_read_pages_with_offset_and_has_more(root: Path) -> None:
    target = root / "long.txt"
    target.write_text("abcdefghij", encoding="utf-8")
    tools = _tools(root)

    code, first, _ = _run(tools, "file_read", path=str(target), max_chars=4)
    assert (code, first["content"], first["has_more"]) == (0, "abcd", True)

    code, second, _ = _run(
        tools,
        "file_read",
        path=str(target),
        offset=first["offset"] + first["chars_returned"],
        max_chars=4,
    )
    assert (code, second["content"], second["has_more"]) == (0, "efgh", True)

    code, third, _ = _run(tools, "file_read", path=str(target), offset=8, max_chars=4)
    assert (code, third["content"], third["has_more"]) == (0, "ij", False)


def test_file_read_honours_the_configured_read_budget(root: Path) -> None:
    target = root / "long.txt"
    target.write_text("x" * 100, encoding="utf-8")

    code, payload, _ = _run(_tools(root, max_read_chars=10), "file_read", path=str(target))

    assert (code, payload["chars_returned"], payload["total_chars"]) == (0, 10, 100)
    assert payload["has_more"] is True


def test_file_read_reports_a_binary_file_without_content(root: Path) -> None:
    target = root / "blob.bin"
    target.write_bytes(b"\x00\x01\x02\x03" * 64)

    code, payload, stderr = _run(_tools(root), "file_read", path=str(target))

    assert (code, stderr) == (0, "")
    assert payload == {"path": str(target), "binary": True, "size_bytes": 256}
    assert "content" not in payload


def test_file_read_outside_the_roots_is_refused_without_a_host_path(
    root: Path, tmp_path: Path
) -> None:
    secret = tmp_path / "outside" / "secret.txt"
    secret.parent.mkdir()
    secret.write_text("classified", encoding="utf-8")

    code, payload, stderr = _run(_tools(root), "file_read", path=str(secret))

    assert (code, payload) == (1, {})
    assert "outside the allowed roots" in stderr
    assert "classified" not in stderr
    # The refusal echoes the caller's own string and nothing the caller did not
    # already know: no resolved root, no host directory layout.
    assert str(root) not in stderr


def test_file_read_missing_path_reports_not_found(root: Path) -> None:
    code, _, stderr = _run(_tools(root), "file_read", path=str(root / "absent.txt"))

    assert code == 1
    assert "does not exist" in stderr


def test_file_read_on_a_directory_points_at_list_dir(root: Path) -> None:
    code, _, stderr = _run(_tools(root), "file_read", path=str(root))

    assert code == 1
    assert "use list_dir" in stderr


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("relative/file.txt", "must be absolute"),
        ("/workspace/../etc/passwd", "'..' segments"),
        ("~/secrets", "must not start with '~'"),
        ("", "must be a non-empty string"),
    ],
)
def test_file_read_rejects_unusable_path_arguments(root: Path, path: str, expected: str) -> None:
    code, _, stderr = _run(_tools(root), "file_read", path=path)

    assert code == 1
    assert expected in stderr


def test_file_read_rejects_a_negative_offset(root: Path) -> None:
    target = root / "note.txt"
    target.write_text("hi", encoding="utf-8")

    code, _, stderr = _run(_tools(root), "file_read", path=str(target), offset=-1)

    assert code == 1
    assert "file_read.offset" in stderr


# --- list_dir ---


def test_list_dir_returns_sorted_typed_entries(root: Path) -> None:
    (root / "b.txt").write_text("bb", encoding="utf-8")
    (root / "a").mkdir()
    os.symlink(str(root / "b.txt"), root / "c_link")

    code, payload, stderr = _run(_tools(root), "list_dir", path=str(root))

    assert (code, stderr) == (0, "")
    assert [entry["path"] for entry in payload["entries"]] == [
        str(root / "a"),
        str(root / "b.txt"),
        str(root / "c_link"),
    ]
    assert [entry["type"] for entry in payload["entries"]] == ["dir", "file", "symlink"]
    sizes = {entry["path"]: entry["size_bytes"] for entry in payload["entries"]}
    assert sizes[str(root / "b.txt")] == 2
    assert payload["truncated"] is False
    assert payload["entry_count"] == 3
    assert payload["depth"] == 1


def test_list_dir_default_depth_does_not_recurse(root: Path) -> None:
    (root / "sub").mkdir()
    (root / "sub" / "deep.txt").write_text("d", encoding="utf-8")

    code, payload, _ = _run(_tools(root), "list_dir", path=str(root))

    assert code == 0
    assert [entry["path"] for entry in payload["entries"]] == [str(root / "sub")]


def test_list_dir_descends_when_asked(root: Path) -> None:
    (root / "sub" / "deeper").mkdir(parents=True)
    (root / "sub" / "deep.txt").write_text("d", encoding="utf-8")
    (root / "sub" / "deeper" / "deepest.txt").write_text("d", encoding="utf-8")

    code, payload, _ = _run(_tools(root), "list_dir", path=str(root), depth=2)

    assert code == 0
    assert [entry["path"] for entry in payload["entries"]] == [
        str(root / "sub"),
        str(root / "sub" / "deep.txt"),
        str(root / "sub" / "deeper"),
    ]


def test_list_dir_hides_dotfiles_unless_asked(root: Path) -> None:
    (root / "visible.txt").write_text("v", encoding="utf-8")
    (root / ".hidden").write_text("h", encoding="utf-8")
    tools = _tools(root)

    _, default, _ = _run(tools, "list_dir", path=str(root))
    _, hidden, _ = _run(tools, "list_dir", path=str(root), include_hidden=True)

    assert [entry["path"] for entry in default["entries"]] == [str(root / "visible.txt")]
    assert [entry["path"] for entry in hidden["entries"]] == [
        str(root / ".hidden"),
        str(root / "visible.txt"),
    ]


def test_list_dir_truncates_at_the_entry_cap(root: Path) -> None:
    for index in range(6):
        (root / f"f{index}.txt").write_text("x", encoding="utf-8")

    code, payload, _ = _run(_tools(root), "list_dir", path=str(root), max_entries=3)

    assert code == 0
    assert payload["truncated"] is True
    assert payload["entry_count"] == 3
    assert len(payload["entries"]) == 3


def test_list_dir_entry_cap_is_clamped_to_the_configured_maximum(root: Path) -> None:
    for index in range(6):
        (root / f"f{index}.txt").write_text("x", encoding="utf-8")

    code, payload, _ = _run(
        _tools(root, max_list_entries=2), "list_dir", path=str(root), max_entries=1000
    )

    assert (code, payload["entry_count"], payload["truncated"]) == (0, 2, True)


def test_list_dir_reports_a_symlinked_directory_without_following_it(
    root: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("classified", encoding="utf-8")
    os.symlink(str(outside), root / "escape")

    code, payload, _ = _run(_tools(root), "list_dir", path=str(root), depth=MAX_LIST_DIR_DEPTH)

    assert code == 0
    assert [entry["path"] for entry in payload["entries"]] == [str(root / "escape")]
    assert payload["entries"][0]["type"] == "symlink"
    assert "secret.txt" not in json.dumps(payload)


def test_list_dir_outside_the_roots_is_refused(root: Path, tmp_path: Path) -> None:
    code, _, stderr = _run(_tools(root), "list_dir", path=str(tmp_path))

    assert code == 1
    assert "outside the allowed roots" in stderr


def test_list_dir_on_a_file_reports_not_a_directory(root: Path) -> None:
    target = root / "note.txt"
    target.write_text("hi", encoding="utf-8")

    code, _, stderr = _run(_tools(root), "list_dir", path=str(target))

    assert code == 1
    assert "not a directory" in stderr


def test_list_dir_rejects_an_out_of_range_depth(root: Path) -> None:
    code, _, stderr = _run(_tools(root), "list_dir", path=str(root), depth=MAX_LIST_DIR_DEPTH + 1)

    assert code == 1
    assert f"between 1 and {MAX_LIST_DIR_DEPTH}" in stderr


def test_list_dir_rejects_a_non_boolean_include_hidden(root: Path) -> None:
    code, _, stderr = _run(_tools(root), "list_dir", path=str(root), include_hidden="yes")

    assert code == 1
    assert "include_hidden must be a boolean" in stderr


# --- file_write ---


def test_file_write_create_writes_the_file_and_returns_byte_counts(root: Path) -> None:
    target = root / "new.txt"

    code, payload, stderr = _run(_tools(root), "file_write", path=str(target), content="hello")

    assert (code, stderr) == (0, "")
    assert target.read_bytes() == b"hello"
    assert payload == {
        "path": str(target),
        "mode": "create",
        "bytes_written": 5,
        "total_bytes": 5,
        "created": True,
    }
    # Byte counts only: the tool never hands the content back into the context.
    assert "content" not in payload


def test_file_write_create_refuses_an_existing_file(root: Path) -> None:
    target = root / "kept.txt"
    target.write_text("original", encoding="utf-8")

    code, _, stderr = _run(_tools(root), "file_write", path=str(target), content="replacement")

    assert code == 1
    assert "already exists" in stderr
    assert target.read_text(encoding="utf-8") == "original"


def test_file_write_overwrite_replaces_the_content(root: Path) -> None:
    target = root / "kept.txt"
    target.write_text("original", encoding="utf-8")

    code, payload, _ = _run(
        _tools(root), "file_write", path=str(target), content="new", mode="overwrite"
    )

    assert code == 0
    assert target.read_bytes() == b"new"
    assert payload["created"] is False


def test_file_write_append_adds_to_the_end(root: Path) -> None:
    target = root / "log.txt"
    target.write_text("first\n", encoding="utf-8")

    code, payload, _ = _run(
        _tools(root), "file_write", path=str(target), content="second\n", mode="append"
    )

    assert code == 0
    assert target.read_bytes() == b"first\nsecond\n"
    assert (payload["bytes_written"], payload["total_bytes"]) == (7, 13)


def test_file_write_creates_missing_parent_directories_inside_the_roots(root: Path) -> None:
    target = root / "a" / "b" / "c.txt"

    code, _, stderr = _run(_tools(root), "file_write", path=str(target), content="deep")

    assert (code, stderr) == (0, "")
    assert target.read_bytes() == b"deep"


def test_file_write_rejects_content_over_the_byte_cap(root: Path) -> None:
    target = root / "big.txt"

    code, _, stderr = _run(
        _tools(root, max_write_bytes=8), "file_write", path=str(target), content="x" * 9
    )

    assert code == 1
    assert "over the 8 byte limit" in stderr
    assert not target.exists()


def test_file_write_outside_the_roots_creates_nothing(root: Path, tmp_path: Path) -> None:
    target = tmp_path / "outside.txt"

    code, _, stderr = _run(_tools(root), "file_write", path=str(target), content="nope")

    assert code == 1
    assert "outside the allowed roots" in stderr
    assert not target.exists()


def test_file_write_refuses_to_write_through_an_existing_symlink(
    root: Path, tmp_path: Path
) -> None:
    victim = root / "real.txt"
    victim.write_text("original", encoding="utf-8")
    link = root / "link.txt"
    os.symlink(str(victim), link)

    code, _, stderr = _run(
        _tools(root), "file_write", path=str(link), content="hijacked", mode="overwrite"
    )

    assert code == 1
    assert "symlink" in stderr
    assert victim.read_text(encoding="utf-8") == "original"
    del tmp_path


def test_file_write_preserves_crlf_line_endings(root: Path) -> None:
    target = root / "crlf.txt"

    code, _, _ = _run(_tools(root), "file_write", path=str(target), content="a\r\nb\r\n")

    assert code == 0
    assert target.read_bytes() == b"a\r\nb\r\n"


def test_file_write_rejects_an_unknown_mode(root: Path) -> None:
    code, _, stderr = _run(
        _tools(root), "file_write", path=str(root / "f.txt"), content="x", mode="patch"
    )

    assert code == 1
    assert "file_write.mode must be one of" in stderr


def test_file_write_rejects_non_string_content(root: Path) -> None:
    code, _, stderr = _run(_tools(root), "file_write", path=str(root / "f.txt"), content=42)

    assert code == 1
    assert "file_write.content must be a string" in stderr


# --- atomicity ---


def test_file_write_leaves_the_original_intact_when_replace_fails(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash at the rename must not produce a half-written file."""
    target = root / "kept.txt"
    target.write_text("original", encoding="utf-8")

    def boom(src: Any, dst: Any, **kwargs: Any) -> None:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(os, "replace", boom)

    code, _, stderr = _run(
        _tools(root), "file_write", path=str(target), content="clobbered", mode="overwrite"
    )

    assert code == 1
    assert "file_write failed on" in stderr
    assert target.read_text(encoding="utf-8") == "original"
    assert _temp_leftovers(root) == []


def test_file_write_leaves_no_partial_file_when_a_new_write_fails(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = root / "new.txt"

    def boom(src: Any, dst: Any, **kwargs: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", boom)

    code, _, _ = _run(_tools(root), "file_write", path=str(target), content="x" * 1000)

    assert code == 1
    assert not target.exists()
    assert _temp_leftovers(root) == []


def test_file_edit_leaves_the_original_intact_when_replace_fails(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = root / "code.py"
    target.write_text("alpha\nbeta\n", encoding="utf-8")

    def boom(src: Any, dst: Any, **kwargs: Any) -> None:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(os, "replace", boom)

    code, _, stderr = _run(
        _tools(root), "file_edit", path=str(target), old_str="beta", new_str="gamma"
    )

    assert code == 1
    assert "file_edit failed on" in stderr
    assert target.read_text(encoding="utf-8") == "alpha\nbeta\n"
    assert _temp_leftovers(root) == []


def test_atomic_write_removes_its_temp_file_when_the_payload_write_fails(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The failure need not be the rename: a mid-write error also cleans up."""
    target = root / "kept.txt"
    target.write_text("original", encoding="utf-8")

    real_fdopen = os.fdopen

    class _FailingHandle:
        def __init__(self, wrapped: Any) -> None:
            self._wrapped = wrapped

        def write(self, data: bytes) -> int:
            raise OSError(28, "No space left on device")

        def __getattr__(self, name: str) -> Any:
            return getattr(self._wrapped, name)

    def failing_fdopen(fd: int, *args: Any, **kwargs: Any) -> Any:
        return _FailingHandle(real_fdopen(fd, *args, **kwargs))

    monkeypatch.setattr(os, "fdopen", failing_fdopen)

    failure = _atomic_write_bytes(target, b"clobbered")

    assert isinstance(failure, OSError)
    assert target.read_text(encoding="utf-8") == "original"
    assert _temp_leftovers(root) == []


# --- file_edit ---


def test_file_edit_replaces_a_unique_match_and_reports_its_line(root: Path) -> None:
    target = root / "code.py"
    target.write_text("one\ntwo\nthree\n", encoding="utf-8")

    code, payload, stderr = _run(
        _tools(root), "file_edit", path=str(target), old_str="three", new_str="THREE"
    )

    assert (code, stderr) == (0, "")
    assert target.read_text(encoding="utf-8") == "one\ntwo\nTHREE\n"
    assert payload == {
        "path": str(target),
        "replaced": True,
        "line": 3,
        "bytes_written": 14,
    }
    assert "content" not in payload


def test_file_edit_reports_the_first_line_of_a_multiline_match(root: Path) -> None:
    target = root / "code.py"
    target.write_text("a\nb\nold one\nold two\nz\n", encoding="utf-8")

    code, payload, _ = _run(
        _tools(root),
        "file_edit",
        path=str(target),
        old_str="old one\nold two",
        new_str="new",
    )

    assert (code, payload["line"]) == (0, 3)
    assert target.read_text(encoding="utf-8") == "a\nb\nnew\nz\n"


def test_file_edit_can_delete_by_replacing_with_an_empty_string(root: Path) -> None:
    target = root / "code.py"
    target.write_text("keep\ndrop\n", encoding="utf-8")

    code, _, _ = _run(_tools(root), "file_edit", path=str(target), old_str="drop\n", new_str="")

    assert code == 0
    assert target.read_text(encoding="utf-8") == "keep\n"


def test_file_edit_reports_a_missing_old_str(root: Path) -> None:
    target = root / "code.py"
    target.write_text("alpha\n", encoding="utf-8")

    code, _, stderr = _run(
        _tools(root), "file_edit", path=str(target), old_str="absent", new_str="x"
    )

    assert code == 1
    assert "not found" in stderr
    assert target.read_text(encoding="utf-8") == "alpha\n"


def test_file_edit_refuses_an_ambiguous_old_str(root: Path) -> None:
    target = root / "code.py"
    target.write_text("dup\ndup\ndup\n", encoding="utf-8")

    code, _, stderr = _run(_tools(root), "file_edit", path=str(target), old_str="dup", new_str="x")

    assert code == 1
    assert "ambiguous, 3 matches" in stderr
    assert "include more context" in stderr
    assert target.read_text(encoding="utf-8") == "dup\ndup\ndup\n"


def test_file_edit_preserves_crlf_outside_the_match(root: Path) -> None:
    target = root / "crlf.txt"
    target.write_bytes(b"one\r\ntwo\r\nthree\r\n")

    code, _, _ = _run(_tools(root), "file_edit", path=str(target), old_str="two", new_str="TWO")

    assert code == 0
    assert target.read_bytes() == b"one\r\nTWO\r\nthree\r\n"


def test_file_edit_refuses_a_missing_file(root: Path) -> None:
    code, _, stderr = _run(
        _tools(root), "file_edit", path=str(root / "absent.py"), old_str="a", new_str="b"
    )

    assert code == 1
    assert "does not exist" in stderr


def test_file_edit_outside_the_roots_is_refused(root: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")

    code, _, stderr = _run(
        _tools(root), "file_edit", path=str(outside), old_str="secret", new_str="x"
    )

    assert code == 1
    assert "outside the allowed roots" in stderr
    assert outside.read_text(encoding="utf-8") == "secret"


def test_file_edit_refuses_to_edit_through_a_symlink(root: Path) -> None:
    victim = root / "real.txt"
    victim.write_text("original\n", encoding="utf-8")
    link = root / "link.txt"
    os.symlink(str(victim), link)

    code, _, stderr = _run(
        _tools(root), "file_edit", path=str(link), old_str="original", new_str="hijacked"
    )

    assert code == 1
    assert "symlink" in stderr
    assert victim.read_text(encoding="utf-8") == "original\n"


def test_file_edit_refuses_a_binary_file(root: Path) -> None:
    target = root / "blob.bin"
    target.write_bytes(b"\x00\x01ab\x00\x02")

    code, _, stderr = _run(_tools(root), "file_edit", path=str(target), old_str="ab", new_str="cd")

    assert code == 1
    assert "binary" in stderr
    assert target.read_bytes() == b"\x00\x01ab\x00\x02"


def test_file_edit_rejects_an_empty_old_str(root: Path) -> None:
    target = root / "code.py"
    target.write_text("alpha\n", encoding="utf-8")

    code, _, stderr = _run(_tools(root), "file_edit", path=str(target), old_str="", new_str="x")

    assert code == 1
    assert "old_str must be a non-empty string" in stderr


def test_file_edit_rejects_a_non_string_new_str(root: Path) -> None:
    target = root / "code.py"
    target.write_text("alpha\n", encoding="utf-8")

    code, _, stderr = _run(_tools(root), "file_edit", path=str(target), old_str="alpha", new_str=7)

    assert code == 1
    assert "new_str must be a string" in stderr
