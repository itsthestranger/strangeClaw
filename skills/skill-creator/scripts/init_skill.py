#!/usr/bin/env python3
"""Scaffold a new strangeClaw Agent Skill directory.

Creates ``<path>/<name>/SKILL.md`` with minimal valid frontmatter (the
``name`` and ``description`` fields ``agent.skills._parse_skill_markdown``
requires) and, for each ``--resources`` entry, an empty
``<name>/<resource>/`` directory with a short README describing what belongs
there.

Usage:
    init_skill.py <name> --path <dir> [--resources scripts,references,assets]

Refuses to run if ``<name>`` does not match ``^[a-z0-9-]{1,64}$``, if an
unsupported resource is requested, or if ``<path>/<name>`` already exists.
Stdlib only.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

_NAME_RE = re.compile(r"^[a-z0-9-]{1,64}$")
_VALID_RESOURCES = ("scripts", "references", "assets")

_RESOURCE_README: dict[str, str] = {
    "scripts": (
        "# scripts\n\n"
        "Executable helpers for this skill. The model runs these with the "
        "`shell` tool; they are inert files until then. Keep each script "
        "single-purpose and describe how to invoke it in SKILL.md.\n"
    ),
    "references": (
        "# references\n\n"
        "Reference material the model reads on demand via "
        "`agent_read_skill_file`, not loaded automatically with the skill "
        "body. Use this for detail that would bloat SKILL.md if inlined.\n"
    ),
    "assets": (
        "# assets\n\n"
        "Non-code files this skill bundles: templates, sample data, "
        "fixtures. Read via `agent_read_skill_file` on demand, same as "
        "references.\n"
    ),
}

_SKILL_MD_TEMPLATE = """---
name: {name}
description: {description}
---

# {title}

## When To Use
Describe when the model should activate this skill.

## Workflow
1. Describe the first step.
"""


def _build_skill_md(name: str) -> str:
    title = name.replace("-", " ").title()
    description = f"Describe what {name} does and when to use it."
    return _SKILL_MD_TEMPLATE.format(name=name, description=description, title=title)


def _parse_resources(raw: str | None) -> list[str]:
    if not raw:
        return []
    resources = [item.strip() for item in raw.split(",") if item.strip()]
    invalid = sorted({item for item in resources if item not in _VALID_RESOURCES})
    if invalid:
        raise ValueError(f"Unsupported resource(s) {invalid!r}; choose from {_VALID_RESOURCES!r}.")
    return resources


def init_skill(name: str, path: Path, resources: list[str]) -> Path:
    """Create the skill directory and return its path."""
    if not _NAME_RE.match(name):
        raise ValueError(f"Skill name {name!r} must match {_NAME_RE.pattern!r}.")

    skill_dir = path / name
    if skill_dir.exists():
        raise FileExistsError(f"Refusing to overwrite existing directory: {skill_dir}")

    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(_build_skill_md(name), encoding="utf-8")

    for resource in resources:
        resource_dir = skill_dir / resource
        resource_dir.mkdir()
        (resource_dir / "README.md").write_text(_RESOURCE_README[resource], encoding="utf-8")

    return skill_dir


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Scaffold a new strangeClaw Agent Skill.")
    parser.add_argument("name", help="Skill name; must match ^[a-z0-9-]{1,64}$.")
    parser.add_argument(
        "--path",
        required=True,
        type=Path,
        help="Directory the new skill directory is created under.",
    )
    parser.add_argument(
        "--resources",
        default="",
        help="Comma-separated resource folders to scaffold: scripts,references,assets.",
    )
    args = parser.parse_args(argv[1:])

    try:
        resources = _parse_resources(args.resources)
        skill_dir = init_skill(args.name, args.path, resources)
    except (ValueError, FileExistsError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"Created skill at {skill_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
