#!/usr/bin/env python3
"""Quick structural validator for an Agent Skill directory.

Checks a skill directory against the same rule strangeClaw's skill loader
(``agent.skills._parse_skill_markdown``) enforces at discovery time, plus a
few authoring-time sanity checks: the frontmatter ``name`` matches
strangeClaw's slug pattern, ``description`` fits the shared budget, the file
carries no leftover ``TODO`` marker, and every ``scripts/``, ``references/``,
or ``assets/`` path mentioned in the body actually exists on disk.

Usage:
    quick_validate.py <skill-dir>

Exits 0 and prints "OK" when the skill passes every check. Exits 1 and lists
every problem found, one per line, otherwise. Stdlib only.

This script adds the repository root to ``sys.path`` so it can import
``agent.skills`` both from a normal repo checkout and from the guest layout
copied into ``/opt/strangeclaw`` (see ``firecracker/rootfs/Dockerfile``): in
both layouts this file lives at ``<root>/skills/skill-creator/scripts/``, so
the root is this file's third parent directory.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from agent.skills import SkillsError, _parse_skill_markdown  # noqa: E402

_NAME_RE = re.compile(r"^[a-z0-9-]{1,64}$")
_MAX_DESCRIPTION_CHARS = 300
_RESOURCE_DIRS = ("scripts", "references", "assets")
_RESOURCE_PATH_RE = re.compile(rf"(?:{'|'.join(_RESOURCE_DIRS)})/[A-Za-z0-9_./-]*[A-Za-z0-9_/-]")
_TRAILING_PUNCTUATION = ".,;:)]}\"'`"


def _find_referenced_paths(body: str) -> set[str]:
    found: set[str] = set()
    for match in _RESOURCE_PATH_RE.finditer(body):
        candidate = match.group(0).rstrip(_TRAILING_PUNCTUATION)
        if candidate and not candidate.endswith("/"):
            found.add(candidate)
    return found


def validate(skill_dir: Path) -> list[str]:
    """Return a list of problems found in `skill_dir`. Empty means valid."""
    problems: list[str] = []

    skill_md_path = skill_dir / "SKILL.md"
    if not skill_md_path.is_file():
        return [f"Missing SKILL.md in {skill_dir}"]

    raw_text = skill_md_path.read_text(encoding="utf-8")

    try:
        metadata, body = _parse_skill_markdown(skill_md_path)
    except SkillsError as exc:
        return [f"SKILL.md frontmatter is invalid: {exc}"]

    name = metadata.get("name")
    if not isinstance(name, str) or not _NAME_RE.match(name):
        problems.append(f"Frontmatter 'name' must match {_NAME_RE.pattern!r}: {name!r}")

    description = metadata.get("description")
    if not isinstance(description, str) or not description.strip():
        problems.append("Frontmatter 'description' is required and must be non-empty.")
    elif len(description) > _MAX_DESCRIPTION_CHARS:
        problems.append(
            f"Frontmatter 'description' is {len(description)} chars; "
            f"must be <= {_MAX_DESCRIPTION_CHARS}."
        )

    if "TODO" in raw_text:
        problems.append("SKILL.md contains a TODO marker.")

    for relative_path in sorted(_find_referenced_paths(body)):
        if not (skill_dir / relative_path).is_file():
            problems.append(f"Body references missing file: {relative_path}")

    return problems


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: quick_validate.py <skill-dir>", file=sys.stderr)
        return 1

    skill_dir = Path(argv[1]).expanduser().resolve()
    if not skill_dir.is_dir():
        print(f"Not a directory: {skill_dir}", file=sys.stderr)
        return 1

    problems = validate(skill_dir)
    if not problems:
        print("OK")
        return 0

    for problem in problems:
        print(problem)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
