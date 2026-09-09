"""Agent Skills discovery and progressive-disclosure file access."""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import yaml

LOGGER = logging.getLogger(__name__)


class SkillsError(RuntimeError):
    """Raised when skill discovery or access fails."""


# Diagnostic severities. ``error`` means the skill was skipped and is not in the
# index; ``warning`` means it loaded but something about it is off.
SEVERITY_ERROR = "error"
SEVERITY_WARNING = "warning"

# Stable diagnostic codes. These are part of the operator-facing contract (they
# appear in `agent_list_skills` observations and in tests), so rename them only
# with the same care as a config key.
DIAGNOSTIC_UNREADABLE = "unreadable"
DIAGNOSTIC_INVALID_FRONTMATTER = "invalid_frontmatter"
DIAGNOSTIC_MISSING_NAME = "missing_name"
DIAGNOSTIC_MISSING_DESCRIPTION = "missing_description"
DIAGNOSTIC_DUPLICATE_NAME = "duplicate_name"
DIAGNOSTIC_NAME_MISMATCH = "name_mismatch"

SKILL_DIAGNOSTIC_CODES: frozenset[str] = frozenset(
    {
        DIAGNOSTIC_UNREADABLE,
        DIAGNOSTIC_INVALID_FRONTMATTER,
        DIAGNOSTIC_MISSING_NAME,
        DIAGNOSTIC_MISSING_DESCRIPTION,
        DIAGNOSTIC_DUPLICATE_NAME,
        DIAGNOSTIC_NAME_MISMATCH,
    }
)

# How many offending directories `summary_line()` names before it counts the rest.
_SUMMARY_ENTRY_CAP = 5


@dataclass(frozen=True, slots=True)
class SkillDiagnostic:
    """One coded problem found while discovering skills.

    ``directory`` is the skill directory's own name -- what an operator sees in
    ``skills/`` -- while ``path`` is the full filesystem path that was examined.
    """

    code: str
    message: str
    path: str
    severity: str
    directory: str


@dataclass(slots=True)
class SkillDefinition:
    """Discovered Agent Skill metadata and resources."""

    name: str
    description: str
    body: str
    path: Path
    files: list[str]


class _SkillLoadError(SkillsError):
    """A discovery-time failure that carries a stable diagnostic code.

    A subclass of :class:`SkillsError` so every existing ``except SkillsError``
    keeps catching it; discovery reads ``.code`` off it to build the diagnostic.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class Skills:
    """Context-only Agent Skills loader."""

    def __init__(self, skills_dir: str, max_file_chars: int = 20000) -> None:
        root = Path(skills_dir).expanduser()
        if not root.is_dir():
            raise SkillsError(f"Skills directory does not exist: {root}")
        if max_file_chars <= 0:
            raise SkillsError("max_file_chars must be greater than zero.")

        self._skills_dir = root
        self._max_file_chars = max_file_chars
        # Populated by _discover; a broken skill records a diagnostic instead of
        # failing startup (warn-don't-fail).
        self._diagnostics: list[SkillDiagnostic] = []
        self._skills = self._discover(root)

    def index(self) -> list[dict[str, str]]:
        """Stage 1 — discovery: return name/description for each skill."""
        return [
            {
                "name": definition.name,
                "description": definition.description,
            }
            for _, definition in sorted(self._skills.items())
        ]

    def has(self, skill_name: str) -> bool:
        """Return whether ``skill_name`` was discovered."""
        return skill_name in self._skills

    def diagnostics(self) -> list[SkillDiagnostic]:
        """Return the coded problems found during discovery, in scan order."""
        return list(self._diagnostics)

    def diagnostics_payload(self) -> list[dict[str, str]]:
        """Return :meth:`diagnostics` as JSON-safe mappings."""
        return [asdict(diagnostic) for diagnostic in self._diagnostics]

    def summary_line(self) -> str:
        """Return a one-line, operator-readable discovery result.

        For example ``"3 skills loaded, 1 skipped: bad-yaml
        (invalid_frontmatter)."``. Adapters and the ``agent_list_skills``
        observation share this string so a broken SKILL.md is distinguishable
        from an absent one without reading the log.
        """
        loaded = len(self._skills)
        skipped = [item for item in self._diagnostics if item.severity == SEVERITY_ERROR]
        warnings = [item for item in self._diagnostics if item.severity != SEVERITY_ERROR]
        noun = "skill" if loaded == 1 else "skills"
        parts = [f"{loaded} {noun} loaded"]
        if skipped:
            parts.append(f"{len(skipped)} skipped: {_format_diagnostic_entries(skipped)}")
        else:
            parts.append("0 skipped")
        line = ", ".join(parts)
        if warnings:
            label = "warning" if len(warnings) == 1 else "warnings"
            line = f"{line}; {len(warnings)} {label}: {_format_diagnostic_entries(warnings)}"
        return f"{line}."

    def get_doc(self, skill_name: str) -> dict[str, Any]:
        """Stage 2 — activation: return body-only SKILL.md and file manifest."""
        definition = self._skills.get(skill_name)
        if definition is None:
            raise SkillsError(f"Unknown skill: {skill_name}")
        return {
            "skill_md": definition.body,
            "files": list(definition.files),
        }

    def read_file(
        self,
        skill_name: str,
        relative_path: str,
        *,
        offset: int = 0,
        max_chars: int | None = None,
    ) -> tuple[str, int, bool]:
        """Stage 3 — execution-time file read with traversal protection.

        Returns ``(chunk, total_chars, has_more)``. ``max_chars`` defaults to
        the configured ``max_file_chars`` when omitted. An ``offset`` at or
        beyond the end of the file returns an empty chunk with ``has_more``
        false.
        """
        definition = self._skills.get(skill_name)
        if definition is None:
            raise SkillsError(f"Unknown skill: {skill_name}")
        if not isinstance(relative_path, str) or not relative_path.strip():
            raise SkillsError("relative_path must be a non-empty string.")
        if offset < 0:
            raise SkillsError("offset must be non-negative.")
        limit = self._max_file_chars if max_chars is None else max_chars
        if limit <= 0:
            raise SkillsError("max_chars must be greater than zero.")

        requested = Path(relative_path.strip())
        if requested.is_absolute():
            raise SkillsError("read_file path must be relative.")
        if ".." in requested.parts:
            raise SkillsError("read_file path traversal is not allowed.")

        skill_root = definition.path.resolve()
        target = (definition.path / requested).resolve()
        if not _is_within(skill_root, target):
            raise SkillsError("read_file target must stay within skill directory.")
        if not target.is_file():
            raise SkillsError(f"Skill file not found: {relative_path}")

        try:
            content = target.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise SkillsError(f"Skill file is not UTF-8 decodable: {relative_path}") from exc

        total_chars = len(content)
        chunk = content[offset : offset + limit]
        has_more = offset + len(chunk) < total_chars
        return chunk, total_chars, has_more

    def _record(
        self,
        *,
        code: str,
        message: str,
        skill_dir: Path,
        severity: str = SEVERITY_ERROR,
    ) -> None:
        self._diagnostics.append(
            SkillDiagnostic(
                code=code,
                message=message,
                path=str(skill_dir),
                severity=severity,
                directory=skill_dir.name,
            )
        )

    def _discover(self, skills_dir: Path) -> dict[str, SkillDefinition]:
        discovered: dict[str, SkillDefinition] = {}
        for skill_dir in sorted(path for path in skills_dir.iterdir() if path.is_dir()):
            skill_doc_path = skill_dir / "SKILL.md"
            if not skill_doc_path.is_file():
                # A directory with no SKILL.md is not a skill at all, so it is
                # not a broken one either: no diagnostic.
                continue

            try:
                metadata, body = _parse_skill_markdown(skill_doc_path)
                name = _required_non_empty_string(
                    metadata,
                    "name",
                    skill_doc_path,
                    code=DIAGNOSTIC_MISSING_NAME,
                )
                description = _required_non_empty_string(
                    metadata,
                    "description",
                    skill_doc_path,
                    code=DIAGNOSTIC_MISSING_DESCRIPTION,
                )
                files = _skill_file_manifest(skill_dir)
            except SkillsError as exc:
                LOGGER.warning("Skipping skill '%s': %s", skill_dir.name, exc)
                self._record(
                    code=getattr(exc, "code", DIAGNOSTIC_INVALID_FRONTMATTER),
                    message=str(exc),
                    skill_dir=skill_dir,
                )
                continue

            if name != skill_dir.name:
                # Loaded anyway: the frontmatter name is what the model must use,
                # and a mismatch is only confusing, not fatal.
                message = (
                    f"Skill frontmatter name '{name}' does not match its directory "
                    f"name '{skill_dir.name}'; the model must reference it as '{name}'."
                )
                LOGGER.warning("Skill '%s': %s", skill_dir.name, message)
                self._record(
                    code=DIAGNOSTIC_NAME_MISMATCH,
                    message=message,
                    skill_dir=skill_dir,
                    severity=SEVERITY_WARNING,
                )

            if name in discovered:
                message = (
                    f"duplicate skill name '{name}' already loaded from "
                    f"'{discovered[name].path.name}'."
                )
                LOGGER.warning("Skipping skill '%s': %s", skill_dir.name, message)
                self._record(
                    code=DIAGNOSTIC_DUPLICATE_NAME,
                    message=message,
                    skill_dir=skill_dir,
                )
                continue

            discovered[name] = SkillDefinition(
                name=name,
                description=description,
                body=body,
                path=skill_dir,
                files=files,
            )
        return discovered


def _parse_skill_markdown(path: Path) -> tuple[dict[str, Any], str]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise _SkillLoadError(
            DIAGNOSTIC_UNREADABLE,
            f"Skill document could not be read: {path}: {exc}",
        ) from exc
    lines = text.splitlines()

    if not lines or lines[0].strip() != "---":
        raise _SkillLoadError(
            DIAGNOSTIC_INVALID_FRONTMATTER,
            f"Skill frontmatter is required and must start with '---': {path}",
        )

    end_index: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_index = idx
            break
    if end_index is None:
        raise _SkillLoadError(
            DIAGNOSTIC_INVALID_FRONTMATTER,
            f"Unterminated skill frontmatter in {path}",
        )

    frontmatter_text = "\n".join(lines[1:end_index])
    body = "\n".join(lines[end_index + 1 :])
    if text.endswith("\n"):
        body = f"{body}\n" if body else ""

    try:
        parsed = yaml.safe_load(frontmatter_text)
    except yaml.YAMLError as exc:
        raise _SkillLoadError(
            DIAGNOSTIC_INVALID_FRONTMATTER,
            f"Invalid YAML frontmatter in {path}: {exc}",
        ) from exc

    if not isinstance(parsed, dict):
        raise _SkillLoadError(
            DIAGNOSTIC_INVALID_FRONTMATTER,
            f"Skill frontmatter must be a YAML mapping in {path}",
        )
    return parsed, body


def _required_non_empty_string(
    metadata: dict[str, Any],
    key: str,
    path: Path,
    *,
    code: str,
) -> str:
    value = metadata.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _SkillLoadError(code, f"Skill frontmatter missing required '{key}' in {path}")
    return value.strip()


def _format_diagnostic_entries(entries: list[SkillDiagnostic]) -> str:
    shown = entries[:_SUMMARY_ENTRY_CAP]
    rendered = ", ".join(f"{item.directory} ({item.code})" for item in shown)
    remaining = len(entries) - len(shown)
    if remaining > 0:
        rendered = f"{rendered}, and {remaining} more"
    return rendered


def _skill_file_manifest(skill_root: Path) -> list[str]:
    resolved_root = skill_root.resolve()
    manifest: list[str] = []

    for dirname in ("scripts", "references", "assets"):
        subdir = skill_root / dirname
        if not subdir.is_dir():
            continue

        for entry in sorted(subdir.rglob("*")):
            if not entry.is_file():
                continue
            resolved = entry.resolve()
            if not _is_within(resolved_root, resolved):
                LOGGER.warning(
                    "Skipping manifest file outside skill directory: %s",
                    entry,
                )
                continue
            manifest.append(resolved.relative_to(resolved_root).as_posix())

    return sorted(manifest)


def _is_within(root: Path, path: Path) -> bool:
    return path == root or root in path.parents
