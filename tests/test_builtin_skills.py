"""Repository-level checks for the skills directory state."""

from __future__ import annotations

from pathlib import Path

from agent.skills import Skills, SkillsError


def _skills_root() -> Path:
    return Path(__file__).resolve().parents[1] / "skills"


def test_repository_skills_are_discoverable() -> None:
    skills = Skills(str(_skills_root()))
    assert skills.index() == [
        {
            "name": "github",
            "description": (
                "Work with the GitHub REST API using configured auth, issues, "
                "pull requests, and repository contents."
            ),
        },
        {
            "name": "notion",
            "description": (
                "Work with the Notion API using configured auth, databases, "
                "data sources, pages, search, querying, and updates."
            ),
        },
        {
            "name": "web-research",
            "description": (
                "Research a topic by formulating searches, evaluating results, "
                "and synthesizing well-sourced findings."
            ),
        },
    ]

    doc = skills.get_doc("web-research")
    assert doc["files"] == []
    skill_md = doc["skill_md"]
    assert "`web_search`" in skill_md
    assert "`web_fetch`" in skill_md
    assert "Source Evaluation" in skill_md
    assert "Iterate" in skill_md or "iterate" in skill_md
    assert "Synthesis Format" in skill_md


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


def test_repository_github_skill_is_self_contained() -> None:
    skills = Skills(str(_skills_root()))
    doc = skills.get_doc("github")

    assert doc["files"] == []
    skill_md = doc["skill_md"]
    assert "`http_request`" in skill_md
    assert 'integration: "github"' in skill_md
    assert "Configured integrations" in skill_md
    assert "host-side broker" in skill_md
    assert "https://api.github.com" in skill_md
    assert "POST /repos/{owner}/{repo}/issues" in skill_md
    assert "GET /repos/{owner}/{repo}/pulls" in skill_md
    assert "GET /repos/{owner}/{repo}/contents/{path}" in skill_md


def test_unknown_skill_lookup_raises() -> None:
    skills = Skills(str(_skills_root()))
    try:
        skills.get_doc("does-not-exist")
        raise AssertionError("Expected unknown skill lookup to fail")
    except SkillsError:
        pass
