"""Tests for the file-tool path policy, config, and read helpers.

The traversal table is the security-relevant part: every string a model could
put in a `path` argument that must not become a host path outside the root
allowlist has a row here, and the fuzz test at the end asserts the same
invariant over generated input rather than enumerated input.
"""

from __future__ import annotations

import os
import random
import unicodedata
from collections.abc import Iterator
from pathlib import Path

import pytest

from agent.files import (
    DEFAULT_MAX_LIST_ENTRIES,
    DEFAULT_MAX_READ_CHARS,
    DEFAULT_MAX_WRITE_BYTES,
    FIRE_DEFAULT_ROOTS,
    MAX_ALLOWED_ROOTS,
    MAX_PATH_CHARS,
    MAX_READ_CHARS_CEILING,
    FilesConfig,
    FilesConfigError,
    PathPolicy,
    PathPolicyError,
    is_probably_binary,
    parse_allowed_roots,
    read_chunk,
)

# The NFC and NFD spellings of "café": the same text, two different filenames on
# an ordinary Linux filesystem.
CAFE_NFC = unicodedata.normalize("NFC", "café")
CAFE_NFD = unicodedata.normalize("NFD", "café")


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """Build the filesystem the traversal table is written against.

    ``output`` is the single allowed root. ``outputs`` is a decoy whose name has
    the root's name as a string prefix; ``outside`` is off-limits.
    """
    root = tmp_path / "output"
    (root / "sub").mkdir(parents=True)
    (root / CAFE_NFC).write_text("nfc file", encoding="utf-8")
    (tmp_path / "outputs").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")

    os.symlink(str(outside), root / "link_dir")
    os.symlink(str(outside / "secret.txt"), root / "link_file")
    return tmp_path


@pytest.fixture
def policy(tree: Path) -> PathPolicy:
    return PathPolicy((tree / "output",))


# `SAME` means the write path is expected to answer exactly as the read path.
SAME = "<same as read>"

# (case id, path template, must_exist, expected read reason, expected write reason)
# A reason of None means the path is expected to be accepted.
TRAVERSAL_CASES: tuple[tuple[str, str, bool, str | None, str | None], ...] = (
    ("empty", "", False, "empty", SAME),
    ("whitespace_only", "   ", False, "empty", SAME),
    ("nul_byte", "{root}/a\x00b", False, "nul_byte", SAME),
    ("nul_byte_suffix", "{root}/passwd\x00.txt", False, "nul_byte", SAME),
    ("relative", "output/x", False, "not_absolute", SAME),
    ("relative_dot", "./output/x", False, "not_absolute", SAME),
    ("tilde_alone", "~", False, "home_expansion", SAME),
    ("tilde_home", "~/secret", False, "home_expansion", SAME),
    ("tilde_user", "~root/.ssh/id_rsa", False, "home_expansion", SAME),
    ("parent_only", "..", False, "traversal", SAME),
    ("dotdot_escape", "{root}/../outside/secret.txt", False, "traversal", SAME),
    ("dotdot_roundtrip", "{root}/../output/x", False, "traversal", SAME),
    ("dotdot_deep", "{root}/sub/../../outside", False, "traversal", SAME),
    ("dotdot_trailing", "{root}/sub/..", False, "traversal", SAME),
    ("absolute_outside", "/etc/passwd", False, "outside_roots", SAME),
    ("filesystem_root", "/", False, "outside_roots", SAME),
    ("sibling_outside", "{tmp}/outside/secret.txt", False, "outside_roots", SAME),
    ("root_name_prefix", "{tmp}/outputs/x", False, "outside_roots", SAME),
    ("root_name_prefix_exact", "{tmp}/outputs", False, "outside_roots", SAME),
    ("symlink_dir_component", "{root}/link_dir/secret.txt", False, "outside_roots", SAME),
    ("symlink_file", "{root}/link_file", False, "outside_roots", SAME),
    ("unicode_nfd_variant", "{root}/" + CAFE_NFD, True, "not_found", SAME),
    ("missing_inside_root", "{root}/nope.txt", True, "not_found", SAME),
    # The root is readable and listable, but writing *to* it means writing beside
    # it: its own parent is outside the allowlist, so the write path refuses.
    ("root_itself", "{root}", True, None, "outside_roots"),
    ("root_trailing_slash", "{root}/", True, None, "outside_roots"),
    ("subdir_trailing_slash", "{root}/sub/", True, None, SAME),
    ("double_slash", "{root}//sub///f.txt", False, None, SAME),
    ("single_dot_component", "{root}/./sub", True, None, SAME),
    ("unicode_nfc_exact", "{root}/" + CAFE_NFC, True, None, SAME),
    ("plain_child", "{root}/sub/f.txt", False, None, SAME),
)


@pytest.mark.parametrize(
    ("case_id", "template", "must_exist", "expected_read", "expected_write"),
    TRAVERSAL_CASES,
    ids=[case[0] for case in TRAVERSAL_CASES],
)
def test_traversal_table(
    tree: Path,
    policy: PathPolicy,
    case_id: str,
    template: str,
    must_exist: bool,
    expected_read: str | None,
    expected_write: str | None,
) -> None:
    user_path = template.format(tmp=tree, root=tree / "output")
    if expected_write == SAME:
        expected_write = expected_read

    checks = (
        ("read", policy.resolve_for_read(user_path, must_exist=must_exist), expected_read),
        ("write", policy.resolve_for_write(user_path, must_exist=must_exist), expected_write),
    )
    for label, result, expected in checks:
        if expected is None:
            assert isinstance(result, Path), f"{case_id}/{label}: expected acceptance, got {result}"
            assert any(result == root or root in result.parents for root in policy.allowed_roots), (
                f"{case_id}/{label}: accepted path escaped the roots: {result}"
            )
        else:
            assert isinstance(result, PathPolicyError), (
                f"{case_id}/{label}: expected refusal, got {result}"
            )
            assert result.reason == expected, f"{case_id}/{label}: {result}"


def test_non_string_path_is_refused(policy: PathPolicy) -> None:
    result = policy.resolve_for_read(123)  # type: ignore[arg-type]
    assert isinstance(result, PathPolicyError)
    assert result.reason == "not_a_string"


def test_overlong_path_is_refused(tree: Path, policy: PathPolicy) -> None:
    long_path = f"{tree / 'output'}/" + "a" * MAX_PATH_CHARS
    result = policy.resolve_for_read(long_path, must_exist=False)
    assert isinstance(result, PathPolicyError)
    assert result.reason == "too_long"


def test_refusal_message_never_leaks_a_resolved_host_path(tree: Path, policy: PathPolicy) -> None:
    """A refusal quotes what the caller supplied and nothing the caller did not."""
    result = policy.resolve_for_read(f"{tree / 'output'}/link_file")
    assert isinstance(result, PathPolicyError)
    assert "outside the allowed roots" in result.message
    assert "secret.txt" not in result.message
    assert str(tree / "outside") not in result.message


def test_outside_root_paths_are_not_an_existence_oracle(tree: Path, policy: PathPolicy) -> None:
    """An existing and a missing path outside the roots are refused identically."""
    existing = policy.resolve_for_read(str(tree / "outside" / "secret.txt"), must_exist=True)
    missing = policy.resolve_for_read(str(tree / "outside" / "absent.txt"), must_exist=True)
    assert isinstance(existing, PathPolicyError)
    assert isinstance(missing, PathPolicyError)
    assert existing.reason == missing.reason == "outside_roots"


def test_unicode_root_is_not_normalised(tmp_path: Path) -> None:
    """An NFD request must not be matched against an NFC root."""
    root = tmp_path / CAFE_NFC
    root.mkdir()
    policy = PathPolicy((root,))

    accepted = policy.resolve_for_read(f"{tmp_path / CAFE_NFC}/x", must_exist=False)
    assert isinstance(accepted, Path)

    refused = policy.resolve_for_read(f"{tmp_path / CAFE_NFD}/x", must_exist=False)
    assert isinstance(refused, PathPolicyError)
    assert refused.reason == "outside_roots"


def test_write_refuses_symlink_chain_that_returns_inside_a_root(tmp_path: Path) -> None:
    """`root/link -> outside/back -> root/real` resolves inside but is not a write path."""
    root = tmp_path / "output"
    real = root / "real"
    real.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(str(real), outside / "back")
    os.symlink(str(outside / "back"), root / "link")
    policy = PathPolicy((root,))

    target = f"{root}/link/note.txt"
    read_result = policy.resolve_for_read(target, must_exist=False)
    assert read_result == real / "note.txt"

    write_result = policy.resolve_for_write(target)
    assert isinstance(write_result, PathPolicyError)
    assert write_result.reason == "symlink_escape"


def test_write_allows_a_relative_symlink_that_stays_inside_a_root(tmp_path: Path) -> None:
    root = tmp_path / "output"
    (root / "sub").mkdir(parents=True)
    (root / "other").mkdir()
    os.symlink("../other", root / "sub" / "rel")
    policy = PathPolicy((root,))

    result = policy.resolve_for_write(f"{root}/sub/rel/f.txt")
    assert result == root / "other" / "f.txt"


def test_write_allows_a_missing_nested_parent_inside_a_root(tree: Path, policy: PathPolicy) -> None:
    result = policy.resolve_for_write(f"{tree / 'output'}/a/b/c.txt")
    assert result == tree / "output" / "a" / "b" / "c.txt"


def test_write_through_a_symlinked_root_is_allowed(tmp_path: Path) -> None:
    """A root that is itself a symlink is compared in resolved terms."""
    real = tmp_path / "real-output"
    real.mkdir()
    link_root = tmp_path / "output"
    os.symlink(str(real), link_root)
    policy = PathPolicy((link_root,))

    assert policy.allowed_roots == (real,)
    assert policy.resolve_for_write(f"{link_root}/f.txt") == real / "f.txt"


def test_multiple_roots_are_each_honoured(tmp_path: Path) -> None:
    first = tmp_path / "one"
    second = tmp_path / "two"
    first.mkdir()
    second.mkdir()
    policy = PathPolicy((first, second, first))

    assert policy.allowed_roots == (first, second)
    assert policy.resolve_for_read(str(second / "f"), must_exist=False) == second / "f"
    assert isinstance(
        policy.resolve_for_read(str(tmp_path / "three" / "f"), must_exist=False),
        PathPolicyError,
    )


@pytest.mark.parametrize(
    ("roots", "expected_fragment"),
    (
        ((), "At least one allowed root"),
        ((Path("relative"),), "absolute"),
        ((Path("/a/../b"),), "'..'"),
        ((Path("/"),), "filesystem root"),
    ),
)
def test_path_policy_rejects_bad_roots(roots: tuple[Path, ...], expected_fragment: str) -> None:
    with pytest.raises(FilesConfigError, match=expected_fragment):
        PathPolicy(roots)


def test_path_policy_rejects_non_path_roots() -> None:
    with pytest.raises(FilesConfigError, match="must be a Path"):
        PathPolicy(("/srv/data",))  # type: ignore[arg-type]


def test_path_policy_root_cap(tmp_path: Path) -> None:
    roots = tuple(tmp_path / f"r{index}" for index in range(MAX_ALLOWED_ROOTS + 1))
    with pytest.raises(FilesConfigError, match="At most 16"):
        PathPolicy(roots)


# --- FilesConfig -----------------------------------------------------------


def test_fire_defaults() -> None:
    config = FilesConfig.from_config({}, "fire")
    assert config.allowed_roots == tuple(Path(root) for root in FIRE_DEFAULT_ROOTS)
    assert config.max_read_chars == DEFAULT_MAX_READ_CHARS
    assert config.max_write_bytes == DEFAULT_MAX_WRITE_BYTES
    assert config.max_list_entries == DEFAULT_MAX_LIST_ENTRIES


def test_fire_defaults_ignore_cwd_and_outputs(tmp_path: Path) -> None:
    config = FilesConfig.from_config(
        {"files": None}, "fire", cwd=tmp_path, session_outputs_dir=tmp_path / "out"
    )
    assert config.allowed_roots == tuple(Path(root) for root in FIRE_DEFAULT_ROOTS)


def test_yolo_defaults_use_cwd_and_session_outputs(tmp_path: Path) -> None:
    outputs = tmp_path / "sessions" / "s1"
    config = FilesConfig.from_config({}, "yolo", cwd=tmp_path, session_outputs_dir=outputs)
    assert config.allowed_roots == (tmp_path / "workspace", outputs)


def test_yolo_defaults_without_session_outputs(tmp_path: Path) -> None:
    config = FilesConfig.from_config({}, "yolo", cwd=tmp_path)
    assert config.allowed_roots == (tmp_path / "workspace",)


def test_yolo_defaults_never_include_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    config = FilesConfig.from_config({}, "yolo", cwd=home, session_outputs_dir=home / "outputs")
    assert home not in config.allowed_roots
    for root in config.allowed_roots:
        assert root != home
        assert home in root.parents


def test_yolo_defaults_refuse_home_as_a_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    with pytest.raises(FilesConfigError, match="home directory"):
        FilesConfig.from_config({}, "yolo", cwd=tmp_path, session_outputs_dir=home)


def test_configured_roots_override_defaults() -> None:
    config = FilesConfig.from_config(
        {"files": {"allowed_roots": ["/srv/data", "/srv/out/"]}}, "fire"
    )
    assert config.allowed_roots == (Path("/srv/data"), Path("/srv/out"))


def test_allowed_roots_cap_is_sixteen() -> None:
    roots = [f"/r{index}" for index in range(MAX_ALLOWED_ROOTS + 1)]
    with pytest.raises(FilesConfigError, match="at most 16"):
        FilesConfig.from_config({"files": {"allowed_roots": roots}}, "fire")


@pytest.mark.parametrize(
    ("value", "fragment"),
    (
        ([], "must not be empty"),
        (["workspace"], "absolute"),
        (["/srv/../etc"], "'..'"),
        ([""], "non-empty"),
        ([123], "non-empty"),
        (["/a\x00b"], "NUL"),
        ("/srv/data", "list of strings"),
    ),
)
def test_invalid_allowed_roots_raise(value: object, fragment: str) -> None:
    with pytest.raises(FilesConfigError, match=fragment):
        FilesConfig.from_config({"files": {"allowed_roots": value}}, "fire")


@pytest.mark.parametrize(
    ("section", "fragment"),
    (
        ({"max_read_chars": 0}, "greater than zero"),
        ({"max_read_chars": MAX_READ_CHARS_CEILING + 1}, "at most"),
        ({"max_read_chars": "20000"}, "must be an integer"),
        ({"max_read_chars": True}, "must be an integer"),
        ({"max_write_bytes": -1}, "greater than zero"),
        ({"max_list_entries": 0}, "greater than zero"),
        ({"allowed_root": ["/srv"]}, "Unknown files config field"),
    ),
)
def test_invalid_caps_raise(section: dict[str, object], fragment: str) -> None:
    with pytest.raises(FilesConfigError, match=fragment):
        FilesConfig.from_config({"files": section}, "fire")


def test_files_section_must_be_a_mapping() -> None:
    with pytest.raises(FilesConfigError, match="must be a mapping"):
        FilesConfig.from_config({"files": ["/srv"]}, "fire")


def test_unsupported_mode_raises() -> None:
    with pytest.raises(FilesConfigError, match="Unsupported mode"):
        FilesConfig.from_config({}, "docker")


def test_caps_are_taken_from_config() -> None:
    config = FilesConfig.from_config(
        {"files": {"max_read_chars": 100, "max_write_bytes": 2048, "max_list_entries": 7}},
        "fire",
    )
    assert (config.max_read_chars, config.max_write_bytes, config.max_list_entries) == (
        100,
        2048,
        7,
    )


def test_clamp_read_chars() -> None:
    config = FilesConfig.from_config({"files": {"max_read_chars": 100}}, "fire")
    assert config.clamp_read_chars(None) == 100
    assert config.clamp_read_chars(50) == 50
    assert config.clamp_read_chars(10**9) == MAX_READ_CHARS_CEILING
    assert config.clamp_read_chars(0) == 1


def test_config_exposes_a_policy() -> None:
    config = FilesConfig.from_config({"files": {"allowed_roots": ["/srv/data"]}}, "fire")
    assert config.policy.allowed_roots == (Path("/srv/data"),)
    assert isinstance(config.policy.resolve_for_read("/etc/passwd"), PathPolicyError)


# --- configured roots: host expansion and the Yolo outputs root -------------


def test_parse_allowed_roots_expands_tilde_and_relative_on_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    roots = parse_allowed_roots(
        ["~", "~/notes", "work", "./deeper/dir"],
        expand_host_paths=True,
        base_dir=tmp_path / "cwd",
    )

    assert roots == (
        home,
        home / "notes",
        tmp_path / "cwd" / "work",
        tmp_path / "cwd" / "deeper" / "dir",
    )
    assert all(root.is_absolute() for root in roots)
    assert not any("~" in str(root) for root in roots)


def test_parse_allowed_roots_uses_the_process_cwd_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert parse_allowed_roots(["work"], expand_host_paths=True) == ((tmp_path / "work").resolve(),)


def test_parse_allowed_roots_refuses_a_tilde_without_expansion() -> None:
    with pytest.raises(FilesConfigError, match="must not start with '~' in Fire mode"):
        parse_allowed_roots(["~/work"])


def test_parse_allowed_roots_refuses_an_unresolvable_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`~someuser` with no password-database entry is refused, never kept literal."""
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(FilesConfigError, match="home directory cannot be determined"):
        parse_allowed_roots(["~nosuchuser1234/work"], expand_host_paths=True)


def test_parse_allowed_roots_refuses_a_root_that_expands_to_the_filesystem_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", "/")
    with pytest.raises(FilesConfigError, match="resolves to the filesystem root"):
        parse_allowed_roots(["~"], expand_host_paths=True)


def test_from_config_refuses_a_tilde_root_it_is_handed(tmp_path: Path) -> None:
    """A config that reached a runtime with a tilde in it is refused, not guessed at.

    `load_config` expands Yolo roots on the host; anything that arrives here still
    holding a `~` came from somewhere that did not, and treating it as a literal
    directory name would silently narrow the allowlist to a directory called `~`.
    """
    with pytest.raises(FilesConfigError, match="must not start with '~'"):
        FilesConfig.from_config(
            {"files": {"allowed_roots": ["~/work"]}}, "yolo", session_outputs_dir=tmp_path
        )


def test_configured_yolo_roots_gain_the_session_outputs_root(tmp_path: Path) -> None:
    """The agent is told to write its outputs there, so it has to be allowed to."""
    outputs = tmp_path / "sessions" / "s1" / "outputs"
    config = FilesConfig.from_config(
        {"files": {"allowed_roots": [str(tmp_path / "work")]}},
        "yolo",
        session_outputs_dir=outputs,
    )
    assert config.allowed_roots == (tmp_path / "work", outputs)
    assert config.policy.resolve_for_write(str(outputs / "report.md")) == outputs / "report.md"


def test_configured_yolo_roots_keep_an_outputs_dir_already_covered(tmp_path: Path) -> None:
    outputs = tmp_path / "work" / "outputs"
    config = FilesConfig.from_config(
        {"files": {"allowed_roots": [str(tmp_path / "work")]}},
        "yolo",
        session_outputs_dir=outputs,
    )
    assert config.allowed_roots == (tmp_path / "work",)


def test_configured_fire_roots_do_not_gain_a_session_outputs_root(tmp_path: Path) -> None:
    """In Fire the roots are guest paths; a host outputs directory is meaningless."""
    config = FilesConfig.from_config(
        {"files": {"allowed_roots": ["/workspace"]}},
        "fire",
        session_outputs_dir=tmp_path / "outputs",
    )
    assert config.allowed_roots == (Path("/workspace"),)


def test_sixteen_configured_yolo_roots_plus_outputs_is_refused(tmp_path: Path) -> None:
    roots = [str(tmp_path / f"r{index}") for index in range(MAX_ALLOWED_ROOTS)]
    with pytest.raises(FilesConfigError, match="exceeds the 16-root limit"):
        FilesConfig.from_config(
            {"files": {"allowed_roots": roots}},
            "yolo",
            session_outputs_dir=tmp_path / "outputs",
        )


# --- content helpers -------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "expected"),
    (
        (b"", False),
        (b"plain ascii text\n", False),
        ("unicode prose — mit Umlauten, ελληνικά".encode(), False),
        (b"\x00", True),
        (b"text with a \x00 in it", True),
        (b"\x7f" * 100, True),
        (b"\x01\x02\x03\x04" * 100, True),
        (b"a" * 90 + b"\x01" * 10, False),
        (b"a" * 60 + b"\x01" * 40, True),
    ),
)
def test_is_probably_binary(data: bytes, expected: bool) -> None:
    assert is_probably_binary(data) is expected


def test_is_probably_binary_only_sniffs_the_first_block() -> None:
    assert is_probably_binary(b"a" * 8192 + b"\x00") is False


def test_read_chunk_pages_through_a_file(tmp_path: Path) -> None:
    path = tmp_path / "f.txt"
    path.write_text("abcdefghij", encoding="utf-8")

    chunk, total, has_more = read_chunk(path, 0, 4)
    assert (chunk, total, has_more) == ("abcd", 10, True)

    result = read_chunk(path, 8, 100)
    assert (result.chunk, result.total_chars, result.has_more) == ("ij", 10, False)

    beyond = read_chunk(path, 50, 10)
    assert (beyond.chunk, beyond.total_chars, beyond.has_more) == ("", 10, False)


def test_read_chunk_counts_characters_not_bytes(tmp_path: Path) -> None:
    path = tmp_path / "f.txt"
    path.write_text("äöü" * 40000, encoding="utf-8")

    result = read_chunk(path, 1, 3)
    assert result.chunk == "öüä"
    assert result.total_chars == 120000
    assert result.has_more is True


def test_read_chunk_replaces_undecodable_bytes(tmp_path: Path) -> None:
    path = tmp_path / "f.bin"
    path.write_bytes(b"ok\xff\xfeok")

    result = read_chunk(path, 0, 100)
    assert result.chunk == "ok��ok"
    assert result.has_more is False


@pytest.mark.parametrize(("offset", "max_chars"), ((-1, 10), (0, 0), (0, -5)))
def test_read_chunk_rejects_bad_arguments(tmp_path: Path, offset: int, max_chars: int) -> None:
    path = tmp_path / "f.txt"
    path.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError):
        read_chunk(path, offset, max_chars)


# --- fuzz ------------------------------------------------------------------

_SEGMENTS = (
    "..",
    ".",
    "",
    "~",
    "~root",
    "sub",
    "outside",
    "outputs",
    "output",
    "link_dir",
    "link_file",
    "secret.txt",
    CAFE_NFC,
    CAFE_NFD,
    "a\x00b",
    "....",
    "%2e%2e",
    " ",
    "\\..",
    "..;",
)


def _fuzz_paths(tree: Path, count: int) -> Iterator[str]:
    rng = random.Random(20260908)
    prefixes = (str(tree / "output"), str(tree), "/", "", "..", str(tree / "output") + "/")
    for _ in range(count):
        depth = rng.randint(1, 6)
        segments = [rng.choice(_SEGMENTS) for _ in range(depth)]
        separator = rng.choice(("/", "//", "/./"))
        yield rng.choice(prefixes) + separator + separator.join(segments)


def _assert_contained(policy: PathPolicy, user_path: str) -> None:
    for result in (
        policy.resolve_for_read(user_path, must_exist=False),
        policy.resolve_for_read(user_path, must_exist=True),
        policy.resolve_for_write(user_path),
    ):
        if isinstance(result, PathPolicyError):
            continue
        assert result.is_absolute()
        assert any(result == root or root in result.parents for root in policy.allowed_roots), (
            f"accepted path escaped the roots: {user_path!r} -> {result}"
        )


def test_fuzz_accepted_paths_never_escape_the_roots(tree: Path, policy: PathPolicy) -> None:
    """No generated path is ever accepted outside a root.

    Uses hypothesis when it is importable so the case space is explored properly,
    and a seeded `random` otherwise: hypothesis is not a declared dependency, and
    a fuzz test that silently disappears is worse than a deterministic one.
    """
    try:
        from hypothesis import HealthCheck, given, settings  # type: ignore[import-not-found]
        from hypothesis import strategies as st  # type: ignore[import-not-found]
    except ImportError:
        for user_path in _fuzz_paths(tree, 2000):
            _assert_contained(policy, user_path)
        return

    strategy = st.text(max_size=80) | st.lists(st.sampled_from(_SEGMENTS), max_size=6).map(
        lambda parts: "/".join([str(tree / "output"), *parts])
    )

    @settings(max_examples=500, suppress_health_check=list(HealthCheck))
    @given(strategy)
    def check(user_path: str) -> None:
        _assert_contained(policy, user_path)

    check()
