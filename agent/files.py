"""Path policy and file helpers shared by the file tools.

Every tool that names a filesystem path — `file_read`, `list_dir`, `file_write`,
`file_edit`, and `shell`/`shell_start`'s `workdir` — funnels its path argument
through :class:`PathPolicy` before touching the disk. The policy answers one question:
*may this model-authored string become that host path?* Everything else (what to
do with the file, how to render it) belongs to the tool.

**Two methods, not one flag.** The public surface is
:meth:`PathPolicy.resolve_for_read` and :meth:`PathPolicy.resolve_for_write`.
Reads and writes are different threat models — a read that escapes leaks a file,
a write that escapes *creates* one — and at the call site ``resolve_for_write(p)``
states the intent that ``resolve(p, for_write=True)`` buries in a boolean. The
parameterised :meth:`PathPolicy.resolve` is kept public for the rare caller whose
intent is itself a variable, and the two named methods are thin wrappers over it.

**Errors are returned, never raised.** Both methods return ``Path |
PathPolicyError``; callers narrow with ``isinstance(result, PathPolicyError)``.
A refused path is an ordinary tool outcome the model should see and correct, not
an exception the tool layer has to catch and re-render. Only operator-facing
misconfiguration raises, as :class:`FilesConfigError`.

**Messages never widen what the caller already knows.** A refusal echoes the
*user-supplied* string (sanitised and length-capped) and never the resolved host
path: in Yolo mode the roots sit inside a real home directory, and
"outside the allowed roots" must not become a directory-layout oracle. For the
same reason containment is decided *before* existence, so a path outside the
roots is always refused as outside — never as "not found", which would answer
"does this file exist?" for arbitrary host paths.

Policy decisions worth stating outright:

* **Absolute POSIX paths only.** A relative path has no unambiguous base — the
  agent's cwd is not necessarily a root — so it is refused rather than guessed at.
* **No ``~`` expansion, ever.** In Yolo the home directory is exactly what the
  root allowlist exists to keep out, so a leading ``~`` is refused outright
  rather than passed through as a literal directory name. The *operator* may
  write ``~`` in a Yolo ``files.allowed_roots`` entry, but that is expanded on the
  host at config load (:func:`parse_allowed_roots` with ``expand_host_paths``),
  so by the time any runtime — and in Fire, any guest — sees a root, it is an
  absolute path with no tilde left in it.
* **No unicode normalisation.** On Linux, ``café`` in NFC and in NFD are two
  different filenames. Normalising either side of the containment check would
  make the policy answer for a path the caller did not name, so both sides are
  compared as the bytes the caller supplied.
* **``..`` is refused, not collapsed.** Lexically collapsing ``a/../b`` is
  correct only when no component is a symlink, so the segment is rejected before
  resolution rather than normalised away.

What this layer does **not** do is close the window between resolving a path and
opening it. A policy that answers questions about the filesystem cannot also be
the thing that holds the file descriptor; keeping the open safe (``O_NOFOLLOW``,
a temporary file in the target directory plus ``os.replace``) belongs to the tool
that performs the write. The policy's job is to decide which paths a tool is
allowed to try at all.

This module is stdlib-only apart from one deliberate import: ``_is_within`` from
:mod:`agent.skills`, so the containment predicate has exactly one definition in
the codebase.
"""

from __future__ import annotations

import codecs
import os
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Literal, NamedTuple

from agent.skills import _is_within

# Default read budget per `file_read` call, and the ceiling a per-call
# `max_chars` argument may raise it to. The default keeps one observation small
# enough to leave room for the rest of the context; the ceiling exists because an
# unbounded per-call override is a context DoS the model can aim at itself.
DEFAULT_MAX_READ_CHARS = 20000
MAX_READ_CHARS_CEILING = 200000

# One `file_write` payload, in bytes. Anything larger is a build artefact or a
# dataset, and belongs in the sandbox via `shell`, not in a tool argument that
# has to survive a round trip through the model's context.
DEFAULT_MAX_WRITE_BYTES = 1024 * 1024

# Entries one `list_dir` call may return before it reports truncation.
DEFAULT_MAX_LIST_ENTRIES = 500

# Roots are an allowlist the operator has to be able to read at a glance, and
# every extra root is another surface the policy has to defend. Sixteen is well
# past any legitimate layout and far short of "the whole filesystem, spelled out".
MAX_ALLOWED_ROOTS = 16

# A path longer than this is not a path a model meant to write; refusing early
# keeps pathological input out of resolution and out of error messages.
MAX_PATH_CHARS = 4096

# Fire runs a purpose-built rootfs, so the roots are fixed mount points rather
# than anything derived from the host.
FIRE_DEFAULT_ROOTS: tuple[str, ...] = ("/output", "/workspace", "/tmp/strangeclaw-work")

# Yolo has no filesystem isolation, so its defaults are deliberately narrow and
# derived from the caller's cwd and the session's own outputs directory. `$HOME`
# is never a default root — see `_yolo_default_roots`.
YOLO_WORKSPACE_DIR_NAME = "workspace"

# `is_probably_binary` sniffing window and threshold.
BINARY_SNIFF_BYTES = 8192
BINARY_NON_TEXT_RATIO = 0.30

# Bytes that appear in ordinary text: printable ASCII, the common control
# characters, and everything >= 0x80 (UTF-8 continuation and lead bytes, which a
# text file is full of). DEL and the remaining C0 controls count as non-text.
_TEXT_BYTES = frozenset(
    {0x07, 0x08, 0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x1B}
    | set(range(0x20, 0x7F))
    | set(range(0x80, 0x100))
)

# Block size for the streaming decode in `read_chunk`. Large enough that a
# multi-megabyte file is a handful of reads, small enough that the peak
# allocation is bounded regardless of file size.
_READ_BLOCK_BYTES = 65536

PathPolicyReason = Literal[
    "empty",
    "not_a_string",
    "nul_byte",
    "too_long",
    "not_absolute",
    "traversal",
    "home_expansion",
    "outside_roots",
    "symlink_escape",
    "not_found",
    "unresolvable",
]


class FilesConfigError(ValueError):
    """Raised when the `files:` config section or a root allowlist is invalid.

    Operator-facing and fatal by design: a bad root list must stop startup, never
    fall back to a wider default. Model-facing path refusals are
    :class:`PathPolicyError` values instead, and are returned rather than raised.
    """


@dataclass(frozen=True, slots=True)
class PathPolicyError:
    """A refused path, returned to the caller instead of raised.

    ``reason`` is the stable machine-readable code (tools may branch on it);
    ``message`` is the operator- and model-facing sentence, which quotes only
    what the caller supplied and never a resolved host path.
    """

    reason: PathPolicyReason
    message: str


class FileChunk(NamedTuple):
    """One window of a text file.

    A :class:`~typing.NamedTuple` so it unpacks as the documented
    ``(chunk, total_chars, has_more)`` triple and still reads by name at the call
    site. ``total_chars`` is the character count of the *whole* decoded file, so
    a caller can report honest progress through a file it only partly read.
    """

    chunk: str
    total_chars: int
    has_more: bool


class PathPolicy:
    """Containment check for model-authored paths against a root allowlist.

    Construction resolves each root once (symlinks included), so a root that is
    itself a symlink — ``/output -> /srv/output``, say — is compared in the same
    terms as the resolved paths it is checked against.
    """

    __slots__ = ("_roots",)

    def __init__(self, allowed_roots: tuple[Path, ...]) -> None:
        if not allowed_roots:
            raise FilesConfigError("At least one allowed root is required.")
        if len(allowed_roots) > MAX_ALLOWED_ROOTS:
            raise FilesConfigError(
                f"At most {MAX_ALLOWED_ROOTS} allowed roots are supported, "
                f"got {len(allowed_roots)}."
            )

        resolved: list[Path] = []
        for root in allowed_roots:
            if not isinstance(root, Path):
                raise FilesConfigError(f"Allowed root must be a Path, got {type(root).__name__}.")
            if not root.is_absolute():
                raise FilesConfigError(f"Allowed root must be an absolute path: {root}")
            if ".." in root.parts:
                raise FilesConfigError(f"Allowed root must not contain '..' segments: {root}")
            try:
                candidate = root.resolve(strict=False)
            except OSError as exc:  # pragma: no cover - resolution of an absolute path
                raise FilesConfigError(
                    f"Allowed root could not be resolved: {root} ({exc})"
                ) from exc
            if candidate == Path(candidate.root):
                raise FilesConfigError(f"Allowed root must not be the filesystem root: {root}")
            if candidate not in resolved:
                resolved.append(candidate)

        self._roots: tuple[Path, ...] = tuple(resolved)

    @property
    def allowed_roots(self) -> tuple[Path, ...]:
        """The resolved roots, in configured order with duplicates dropped."""
        return self._roots

    def resolve_for_read(
        self, user_path: str, *, must_exist: bool = True
    ) -> Path | PathPolicyError:
        """Resolve ``user_path`` for reading or listing."""
        return self.resolve(user_path, must_exist=must_exist, for_write=False)

    def resolve_for_write(
        self, user_path: str, *, must_exist: bool = False
    ) -> Path | PathPolicyError:
        """Resolve ``user_path`` for creating, replacing, or editing a file.

        Adds two checks over the read path: the *parent* directory must resolve
        inside a root as well (so a write can never land beside the roots via a
        parent that resolves elsewhere), and no existing component of the path
        may be a symlink whose target leaves the roots. The second is the check a
        plain ``resolve()`` cannot make: ``/output/link/x`` where
        ``/output/link -> /etc`` resolves to ``/etc/x`` and is caught, but
        ``/output/link/../x`` would resolve back inside — harmless for a read,
        and not something a write should be allowed to rely on.

        The parent is *not* required to exist, so a tool may create intermediate
        directories; a non-existent parent still has to be lexically inside a root.
        """
        return self.resolve(user_path, must_exist=must_exist, for_write=True)

    def resolve(
        self,
        user_path: str,
        *,
        must_exist: bool,
        for_write: bool = False,
    ) -> Path | PathPolicyError:
        """Validate and resolve ``user_path``, returning the path or a refusal."""
        lexical = _lexical_path(user_path)
        if isinstance(lexical, PathPolicyError):
            return lexical

        try:
            resolved = lexical.resolve(strict=False)
        except OSError:
            return PathPolicyError(
                "unresolvable",
                f"Path could not be resolved: {shown_path(user_path)}",
            )

        if not self._contains(resolved):
            return _outside(user_path)

        if for_write:
            parent = lexical.parent
            try:
                resolved_parent = parent.resolve(strict=False)
            except OSError:
                return PathPolicyError(
                    "unresolvable",
                    f"Path could not be resolved: {shown_path(user_path)}",
                )
            if not self._contains(resolved_parent):
                return _outside(user_path)
            escape = self._symlink_escape(lexical)
            if escape is not None:
                return escape

        if must_exist and not os.path.exists(resolved):
            return PathPolicyError(
                "not_found",
                f"Path does not exist: {shown_path(user_path)}",
            )

        return resolved

    def _contains(self, resolved: Path) -> bool:
        return any(_is_within(root, resolved) for root in self._roots)

    def _symlink_escape(self, lexical: Path) -> PathPolicyError | None:
        """Refuse if any existing component of ``lexical`` is a symlink out of the roots.

        Walks the path from the filesystem root downwards and inspects each
        symlink's **immediate** target — ``os.readlink``, normalised lexically for
        a relative link — rather than the end of the resolution chain. Checking
        the resolved chain here would be dead code: whatever it caught, the
        containment check on the resolved path caught first. The immediate target
        is what makes this check add something, namely the chain that leaves the
        roots and comes back (``/output/link -> /outside/back``, itself a symlink
        to ``/output/real``). Such a path resolves inside a root, so a
        resolve-only policy would let a *write* travel through a directory the
        operator never allowed. Reads are deliberately left alone: following that
        link only ever yields bytes that live inside a root.

        A symlink whose target is an *ancestor* of a root is fine — ``/tmp`` may
        itself be a symlink on the host while ``/tmp/strangeclaw-work`` is a
        legitimate root — because the containment check on the fully resolved
        path still has the last word for everything below it.
        """
        prefix = Path(lexical.root)
        for part in lexical.parts[1:]:
            prefix = prefix / part
            if not os.path.islink(prefix):
                if not os.path.lexists(prefix):
                    # Nothing below an absent component exists either.
                    return None
                continue
            try:
                raw_target = os.readlink(prefix)
            except OSError:
                return PathPolicyError(
                    "unresolvable",
                    f"Path could not be resolved: {shown_path(str(lexical))}",
                )
            target = Path(os.path.normpath(os.path.join(os.path.dirname(str(prefix)), raw_target)))
            if not any(
                _is_within(root, target) or _is_within(target, root) for root in self._roots
            ):
                return PathPolicyError(
                    "symlink_escape",
                    "Path crosses a symlink that points outside the allowed roots: "
                    f"{shown_path(str(lexical))}",
                )
        return None


@dataclass(frozen=True, slots=True)
class FilesConfig:
    """Validated `files:` settings plus the roots the file tools may touch."""

    allowed_roots: tuple[Path, ...]
    max_read_chars: int = DEFAULT_MAX_READ_CHARS
    max_write_bytes: int = DEFAULT_MAX_WRITE_BYTES
    max_list_entries: int = DEFAULT_MAX_LIST_ENTRIES
    _policy: PathPolicy = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_policy", PathPolicy(self.allowed_roots))

    @property
    def policy(self) -> PathPolicy:
        """The :class:`PathPolicy` built from ``allowed_roots``."""
        return self._policy

    def clamp_read_chars(self, requested: int | None) -> int:
        """Resolve a per-call ``max_chars`` argument against the configured budget.

        ``None`` means "use the configured default"; anything else is clamped
        into ``1..MAX_READ_CHARS_CEILING`` so a hostile or confused argument
        cannot pull an unbounded amount of a file into the context.
        """
        if requested is None:
            return self.max_read_chars
        return max(1, min(int(requested), MAX_READ_CHARS_CEILING))

    @classmethod
    def from_config(
        cls,
        config: dict[str, Any],
        mode: str,
        *,
        cwd: Path | None = None,
        session_outputs_dir: Path | None = None,
    ) -> FilesConfig:
        """Build a config from the agent config dict for ``mode``.

        The `files:` section may be absent entirely, in which case the mode's
        defaults apply. Anything present but wrong raises
        :class:`FilesConfigError`: a typo in a root must stop the run, never
        silently widen or narrow what the agent may touch.
        """
        if mode not in ("fire", "yolo"):
            raise FilesConfigError(f"Unsupported mode for files config: {mode!r}")
        if not isinstance(config, dict):
            raise FilesConfigError("Config must be a mapping.")

        section = config.get("files")
        if section is None:
            section = {}
        if not isinstance(section, dict):
            raise FilesConfigError("Config field files must be a mapping.")

        unknown = sorted(
            set(section)
            - {"allowed_roots", "max_read_chars", "max_write_bytes", "max_list_entries"}
        )
        if unknown:
            raise FilesConfigError(f"Unknown files config field(s): {', '.join(unknown)}")

        if "allowed_roots" in section:
            # The roots reaching this point are already absolute: in Yolo the host
            # expanded `~` and relative entries at config load, and in Fire both
            # forms were refused there. Parsing them again here is the fail-closed
            # half of that — a runtime handed a config from anywhere else still
            # gets the strict rules rather than a tilde it would treat as a
            # literal directory name.
            roots = parse_allowed_roots(section["allowed_roots"])
            if mode == "yolo":
                roots = _with_session_outputs_root(roots, session_outputs_dir)
        elif mode == "fire":
            roots = tuple(Path(root) for root in FIRE_DEFAULT_ROOTS)
        else:
            roots = _yolo_default_roots(cwd, session_outputs_dir)

        return cls(
            allowed_roots=roots,
            max_read_chars=_parse_cap(
                section,
                "max_read_chars",
                DEFAULT_MAX_READ_CHARS,
                maximum=MAX_READ_CHARS_CEILING,
            ),
            max_write_bytes=_parse_cap(section, "max_write_bytes", DEFAULT_MAX_WRITE_BYTES),
            max_list_entries=_parse_cap(section, "max_list_entries", DEFAULT_MAX_LIST_ENTRIES),
        )


def is_probably_binary(data: bytes) -> bool:
    """Heuristic: does ``data`` look like a binary file rather than text?

    A NUL byte in the first 8 KiB settles it — no text encoding this runtime
    reads produces one. Otherwise the sample is binary when more than 30 % of it
    is outside the printable/whitespace range, which catches compiled objects and
    compressed archives while leaving UTF-8 prose in any script alone (every byte
    >= 0x80 counts as text, so non-Latin text is never mistaken for binary).
    """
    sample = bytes(data[:BINARY_SNIFF_BYTES])
    if not sample:
        return False
    if b"\x00" in sample:
        return True
    non_text = sum(1 for byte in sample if byte not in _TEXT_BYTES)
    return non_text / len(sample) > BINARY_NON_TEXT_RATIO


def read_chunk(path: Path, offset: int, max_chars: int) -> FileChunk:
    """Read ``max_chars`` characters of ``path`` starting at character ``offset``.

    Decodes as UTF-8 with ``errors="replace"`` — a tool that refused to show a
    file with one bad byte in it would be less useful than one that shows the
    byte as U+FFFD. The decode is incremental and the file is streamed in blocks,
    so ``total_chars`` is exact for a file of any size without the whole file
    ever being held as one string.
    """
    if offset < 0:
        raise ValueError("offset must not be negative.")
    if max_chars <= 0:
        raise ValueError("max_chars must be greater than zero.")

    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    pieces: list[str] = []
    collected = 0
    total = 0

    with open(path, "rb") as handle:
        while True:
            block = handle.read(_READ_BLOCK_BYTES)
            text = decoder.decode(block, final=not block)
            if text:
                start = max(0, offset - total)
                if start < len(text) and collected < max_chars:
                    piece = text[start : start + (max_chars - collected)]
                    pieces.append(piece)
                    collected += len(piece)
                total += len(text)
            if not block:
                break

    return FileChunk(
        chunk="".join(pieces),
        total_chars=total,
        has_more=offset + collected < total,
    )


def _lexical_path(user_path: str) -> Path | PathPolicyError:
    """Validate the raw string and turn it into an absolute, ``..``-free path."""
    if not isinstance(user_path, str):
        return PathPolicyError(
            "not_a_string",
            f"Path must be a string, got {type(user_path).__name__}.",
        )
    if not user_path.strip():
        return PathPolicyError("empty", "Path must be a non-empty string.")
    if "\x00" in user_path:
        return PathPolicyError("nul_byte", "Path must not contain NUL bytes.")
    if len(user_path) > MAX_PATH_CHARS:
        return PathPolicyError(
            "too_long",
            f"Path must be at most {MAX_PATH_CHARS} characters.",
        )

    candidate = user_path.strip()
    pure = PurePosixPath(candidate)
    if pure.parts and pure.parts[0].startswith("~"):
        return PathPolicyError(
            "home_expansion",
            "Path must not start with '~'; home expansion is not performed: "
            f"{shown_path(user_path)}",
        )
    if ".." in pure.parts:
        return PathPolicyError(
            "traversal",
            f"Path must not contain '..' segments: {shown_path(user_path)}",
        )
    if not pure.is_absolute():
        return PathPolicyError(
            "not_absolute",
            f"Path must be absolute: {shown_path(user_path)}",
        )
    return Path(pure)


def _outside(user_path: str) -> PathPolicyError:
    return PathPolicyError(
        "outside_roots",
        f"Path is outside the allowed roots: {shown_path(user_path)}",
    )


def shown_path(user_path: str, limit: int = 120) -> str:
    """Render a user-supplied path for an error message.

    Non-printable characters become ``?`` and the string is length-capped: the
    message goes into a transcript and, in Yolo, into the operator's terminal.
    """
    cleaned = "".join(char if char.isprintable() else "?" for char in user_path)
    if len(cleaned) > limit:
        cleaned = cleaned[:limit] + "..."
    return repr(cleaned)


def parse_allowed_roots(
    value: Any,
    *,
    expand_host_paths: bool = False,
    base_dir: Path | None = None,
) -> tuple[Path, ...]:
    """Validate a configured ``files.allowed_roots`` value into absolute paths.

    The rules every caller shares: a non-empty list of at most
    :data:`MAX_ALLOWED_ROOTS` non-empty strings, no NUL byte, no ``..`` segment.

    ``expand_host_paths`` is the one difference between the two callers, and it is
    a *mode* difference. In Yolo the roots name directories on the machine the
    operator is sitting at, so ``~``/``~user`` and a path relative to the process
    cwd are conveniences the host can resolve unambiguously — and does, here, once
    at config load, so nothing downstream ever sees a tilde. In Fire the roots
    name mount points *inside the microVM*: ``~`` and a relative path have no
    meaning there, and expanding them host-side would write a host directory name
    into the guest's payload. So with ``expand_host_paths`` false both forms are
    refused outright.

    ``base_dir`` is the base for relative entries (default: the process cwd) and
    is only consulted when ``expand_host_paths`` is true.
    """
    if not isinstance(value, list | tuple) or isinstance(value, str):
        raise FilesConfigError("Config field files.allowed_roots must be a list of strings.")
    entries = list(value)
    if not entries:
        raise FilesConfigError("Config field files.allowed_roots must not be empty.")
    if len(entries) > MAX_ALLOWED_ROOTS:
        raise FilesConfigError(
            f"Config field files.allowed_roots allows at most {MAX_ALLOWED_ROOTS} roots, "
            f"got {len(entries)}."
        )

    roots: list[Path] = []
    for entry in entries:
        if not isinstance(entry, str) or not entry.strip():
            raise FilesConfigError(
                "Config field files.allowed_roots entries must be non-empty strings."
            )
        if "\x00" in entry:
            raise FilesConfigError("Config field files.allowed_roots entries must not contain NUL.")
        text = entry.strip()
        pure = PurePosixPath(text)
        if ".." in pure.parts:
            raise FilesConfigError(
                f"Config field files.allowed_roots entries must not contain '..': {entry!r}"
            )
        if expand_host_paths:
            roots.append(_expand_host_root(text, base_dir))
            continue
        if pure.parts and pure.parts[0].startswith("~"):
            raise FilesConfigError(
                "Config field files.allowed_roots entries must not start with '~' in Fire mode: "
                f"{entry!r} — Fire roots are guest paths, and home expansion is host-only."
            )
        if not pure.is_absolute():
            raise FilesConfigError(
                f"Config field files.allowed_roots entries must be absolute POSIX paths: {entry!r}"
            )
        roots.append(Path(pure))
    return tuple(roots)


def _expand_host_root(text: str, base_dir: Path | None) -> Path:
    """Resolve one operator-written Yolo root against the host filesystem."""
    try:
        expanded = Path(text).expanduser()
    except RuntimeError as exc:
        # No home to expand against: `$HOME` unset, or `~user` naming a user this
        # host has no password-database entry for.
        raise FilesConfigError(
            f"Config field files.allowed_roots entry {text!r} uses '~' but the "
            f"home directory cannot be determined ({exc})."
        ) from exc
    if expanded.parts and expanded.parts[0].startswith("~"):
        # Defensive: `os.path.expanduser` returns the string unchanged when it
        # cannot resolve the user, and only `Path.expanduser` promises to raise.
        # An unexpanded tilde must never survive as a literal directory name.
        raise FilesConfigError(
            f"Config field files.allowed_roots entry {text!r} names a home directory "
            "this host cannot resolve."
        )
    if not expanded.is_absolute():
        base = Path(base_dir) if base_dir is not None else Path.cwd()
        expanded = base / expanded
    resolved = expanded.resolve(strict=False)
    if resolved == Path(resolved.root):
        raise FilesConfigError(
            f"Config field files.allowed_roots entry {text!r} resolves to the filesystem root."
        )
    return resolved


def _with_session_outputs_root(
    roots: tuple[Path, ...],
    session_outputs_dir: Path | None,
) -> tuple[Path, ...]:
    """Append the session outputs directory to an operator-configured Yolo list.

    The agent is *told*, in every prompt, to leave the user's files in its output
    directory, and the adapter exports exactly what it finds there. A root
    allowlist that excludes that directory would therefore refuse the one write
    the run exists to produce, so the runtime adds its own outputs directory
    rather than making every operator remember to. It is appended only when no
    configured root already contains it, and never replaces anything.
    """
    if session_outputs_dir is None:
        return roots
    outputs = Path(session_outputs_dir).resolve(strict=False)
    if any(_is_within(root, outputs) for root in roots):
        return roots
    if len(roots) >= MAX_ALLOWED_ROOTS:
        raise FilesConfigError(
            f"Config field files.allowed_roots has {len(roots)} roots and Yolo mode adds the "
            f"session outputs directory, which exceeds the {MAX_ALLOWED_ROOTS}-root limit. "
            "List at most one fewer root, or include the outputs directory in one of them."
        )
    return (*roots, outputs)


def _yolo_default_roots(
    cwd: Path | None,
    session_outputs_dir: Path | None,
) -> tuple[Path, ...]:
    """Default roots for Yolo mode: a workspace under the caller's cwd, plus outputs.

    Yolo has no filesystem isolation, so the defaults have to be narrow *and*
    provably not the user's home directory — an agent that defaults to writing
    anywhere under ``$HOME`` is a different product. Both candidates are checked
    against the resolved home directory and refused if they land on it; an
    operator who genuinely wants a wider root has to say so in config.
    """
    base = Path(cwd) if cwd is not None else Path.cwd()
    candidates = [base / YOLO_WORKSPACE_DIR_NAME]
    if session_outputs_dir is not None:
        candidates.append(Path(session_outputs_dir))

    try:
        home: Path | None = Path.home().resolve(strict=False)
    except (RuntimeError, OSError):  # pragma: no cover - only when HOME is unresolvable
        home = None

    roots: list[Path] = []
    for candidate in candidates:
        resolved = candidate.resolve(strict=False)
        if not resolved.is_absolute():  # pragma: no cover - resolve() always returns absolute
            raise FilesConfigError(f"Yolo default file root is not absolute: {candidate}")
        if resolved == Path(resolved.root):
            raise FilesConfigError(
                "Yolo default file root resolved to the filesystem root; "
                "set files.allowed_roots explicitly."
            )
        if home is not None and resolved == home:
            raise FilesConfigError(
                "Yolo default file root resolved to the home directory; "
                "set files.allowed_roots explicitly."
            )
        roots.append(resolved)
    return tuple(roots)


def _parse_cap(
    section: dict[str, Any], key: str, default: int, *, maximum: int | None = None
) -> int:
    if key not in section:
        return default
    value = section[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise FilesConfigError(f"Config field files.{key} must be an integer.")
    if value <= 0:
        raise FilesConfigError(f"Config field files.{key} must be greater than zero.")
    if maximum is not None and value > maximum:
        raise FilesConfigError(f"Config field files.{key} must be at most {maximum}.")
    return value
