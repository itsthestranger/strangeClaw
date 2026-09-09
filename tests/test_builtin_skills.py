"""Repository-level checks for the skills directory state."""

from __future__ import annotations

import json
import re
from pathlib import Path

from agent.skills import Skills, SkillsError

_JSON_FENCE_RE = re.compile(r"```json\n(.*?)```", re.DOTALL)

_GITHUB_REFERENCE_FILES = [
    "references/actions.md",
    "references/contents-write.md",
    "references/git-data.md",
    "references/pulls-and-reviews.md",
    "references/search.md",
]


def _skills_root() -> Path:
    return Path(__file__).resolve().parents[1] / "skills"


def _skill_markdown_files(skills_root: Path) -> list[Path]:
    """Every SKILL.md plus every references/*.md across every skill, sorted."""
    files = sorted(skills_root.glob("*/SKILL.md"))
    files += sorted(skills_root.glob("*/references/*.md"))
    return files


def test_repository_skills_are_discoverable() -> None:
    """Every `skills/<name>/SKILL.md` is in the index, sorted, with a usable description.

    Derived from the directory rather than a hardcoded list so adding a skill
    does not break this test; the per-skill content checks live in the
    per-skill test modules.
    """
    skills = Skills(str(_skills_root()))
    index = skills.index()

    expected_names = sorted(path.parent.name for path in _skills_root().glob("*/SKILL.md"))
    assert expected_names, "no bundled skills found"
    assert [entry["name"] for entry in index] == expected_names
    for entry in index:
        assert set(entry) == {"name", "description"}
        assert entry["description"].strip()
        assert len(entry["description"]) <= 300

    by_name = {entry["name"]: entry["description"] for entry in index}
    assert by_name["github"] == (
        "Work with the GitHub REST API using configured auth, issues, "
        "pull requests, and repository contents."
    )
    assert by_name["web-research"] == (
        "Research a topic by formulating searches, evaluating results, "
        "and synthesizing well-sourced findings."
    )


def test_repository_notion_skill_is_self_contained() -> None:
    skills = Skills(str(_skills_root()))
    doc = skills.get_doc("notion")

    assert doc["files"] == []
    skill_md = doc["skill_md"]
    assert "`http_request`" in skill_md
    assert 'integration: "notion"' in skill_md
    assert "Configured integrations" in skill_md
    assert "host-side broker" in skill_md
    assert "https://api.notion.com" in skill_md
    assert "POST /v1/databases" in skill_md
    assert "GET /v1/databases/{database_id}" in skill_md
    assert "PATCH /v1/data_sources/{data_source_id}" in skill_md
    assert "POST /v1/data_sources/{data_source_id}/query" in skill_md
    assert "POST /v1/search" in skill_md
    assert "PATCH /v1/pages/{page_id}/markdown" in skill_md


def test_repository_github_skill_is_a_router_with_references() -> None:
    """github/SKILL.md is a short router; endpoint depth lives in references/*.md."""
    skills = Skills(str(_skills_root()))
    doc = skills.get_doc("github")

    assert doc["files"] == _GITHUB_REFERENCE_FILES
    skill_md = doc["skill_md"]
    assert "`http_request`" in skill_md
    assert 'integration: "github"' in skill_md
    assert "Configured integrations" in skill_md
    assert "host-side broker" in skill_md
    assert "https://api.github.com" in skill_md
    assert "POST /repos/{owner}/{repo}/issues" in skill_md
    assert "GET /repos/{owner}/{repo}/pulls" in skill_md
    assert "GET /repos/{owner}/{repo}/contents/{path}" in skill_md

    skill_md_path = _skills_root() / "github" / "SKILL.md"
    line_count = len(skill_md_path.read_text(encoding="utf-8").splitlines())
    assert line_count <= 120, f"github/SKILL.md is {line_count} lines, expected <= 120"


def test_repository_github_skill_manifest_lists_all_references() -> None:
    skills = Skills(str(_skills_root()))
    doc = skills.get_doc("github")

    assert doc["files"] == _GITHUB_REFERENCE_FILES
    for relative_path in _GITHUB_REFERENCE_FILES:
        content, _total_chars, _has_more = skills.read_file("github", relative_path)
        assert content.strip(), f"{relative_path} is empty"


def test_all_skill_json_fences_parse_as_valid_json() -> None:
    """Every fenced ```json block in every skill's SKILL.md/references is valid JSON.

    These fences are the argument payloads a model would copy verbatim into an
    `http_request` (or similar) tool call, so a malformed one is a broken
    example, not just a formatting nit.
    """
    skills_root = _skills_root()
    markdown_files = _skill_markdown_files(skills_root)
    assert markdown_files, "no skill markdown files found"

    failures: list[str] = []
    checked_any_block = False
    for path in markdown_files:
        text = path.read_text(encoding="utf-8")
        relative_path = path.relative_to(skills_root)
        for block_index, match in enumerate(_JSON_FENCE_RE.finditer(text)):
            checked_any_block = True
            raw = match.group(1)
            try:
                json.loads(raw)
            except json.JSONDecodeError as exc:
                failures.append(f"{relative_path} block #{block_index}: {exc}")

    assert checked_any_block, "no ```json fenced blocks found across all skills"
    assert not failures, "invalid JSON in fenced blocks:\n" + "\n".join(failures)


def test_unknown_skill_lookup_raises() -> None:
    skills = Skills(str(_skills_root()))
    try:
        skills.get_doc("does-not-exist")
        raise AssertionError("Expected unknown skill lookup to fail")
    except SkillsError:
        pass
