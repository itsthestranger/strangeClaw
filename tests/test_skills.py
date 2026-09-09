"""Tests for Agent Skills discovery and context-file access."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from agent.skills import SKILL_DIAGNOSTIC_CODES, Skills, SkillsError


def _write_skill(
    root: Path,
    dir_name: str,
    *,
    name: str,
    description: str,
    body: str,
) -> Path:
    skill_dir = root / dir_name
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_md = f"---\nname: {name}\ndescription: {description}\nversion: 1.0.0\n---\n{body}\n"
    (skill_dir / "SKILL.md").write_text(skill_md, encoding="utf-8")
    return skill_dir


def test_skills_discovery_index_doc_and_directory_changes(tmp_path: Path) -> None:
    alpha = _write_skill(
        tmp_path,
        "alpha-dir",
        name="alpha",
        description="Alpha description",
        body="# Alpha\n\nAlpha body.",
    )
    (alpha / "references").mkdir()
    (alpha / "references" / "guide.md").write_text("alpha guide", encoding="utf-8")

    _write_skill(
        tmp_path,
        "beta-dir",
        name="beta",
        description="Beta description",
        body="# Beta\n\nBeta body.",
    )
    (tmp_path / "missing-skill-md").mkdir()

    skills = Skills(str(tmp_path))
    assert skills.index() == [
        {"name": "alpha", "description": "Alpha description"},
        {"name": "beta", "description": "Beta description"},
    ]

    alpha_doc = skills.get_doc("alpha")
    assert alpha_doc["skill_md"].startswith("# Alpha")
    assert alpha_doc["files"] == ["references/guide.md"]

    _write_skill(
        tmp_path,
        "gamma-dir",
        name="gamma",
        description="Gamma description",
        body="# Gamma\n\nGamma body.",
    )
    updated = Skills(str(tmp_path))
    assert [entry["name"] for entry in updated.index()] == ["alpha", "beta", "gamma"]

    shutil.rmtree(tmp_path / "alpha-dir")
    removed = Skills(str(tmp_path))
    assert [entry["name"] for entry in removed.index()] == ["beta", "gamma"]


def test_skills_skips_missing_or_invalid_frontmatter(tmp_path: Path) -> None:
    valid = _write_skill(
        tmp_path,
        "valid-skill",
        name="valid",
        description="Valid description",
        body="Valid body.",
    )
    del valid

    no_frontmatter_dir = tmp_path / "no-frontmatter"
    no_frontmatter_dir.mkdir()
    (no_frontmatter_dir / "SKILL.md").write_text("# no frontmatter\n", encoding="utf-8")

    malformed_yaml_dir = tmp_path / "bad-yaml"
    malformed_yaml_dir.mkdir()
    (malformed_yaml_dir / "SKILL.md").write_text(
        "---\nname: [unterminated\ndescription: bad\n---\nBody\n",
        encoding="utf-8",
    )

    missing_name_dir = tmp_path / "missing-name"
    missing_name_dir.mkdir()
    (missing_name_dir / "SKILL.md").write_text(
        "---\ndescription: missing name\n---\nBody\n",
        encoding="utf-8",
    )

    missing_description_dir = tmp_path / "missing-description"
    missing_description_dir.mkdir()
    (missing_description_dir / "SKILL.md").write_text(
        "---\nname: missing-description\n---\nBody\n",
        encoding="utf-8",
    )

    skills = Skills(str(tmp_path))
    assert skills.index() == [{"name": "valid", "description": "Valid description"}]


def test_skills_manifest_uses_standard_subdirectories_only(tmp_path: Path) -> None:
    skill_dir = _write_skill(
        tmp_path,
        "skill",
        name="api-integration",
        description="API integration skill",
        body="Body.",
    )

    (skill_dir / "references").mkdir()
    (skill_dir / "references" / "guide.md").write_text("guide", encoding="utf-8")
    (skill_dir / "scripts").mkdir()
    (skill_dir / "scripts" / "run.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (skill_dir / "assets").mkdir()
    (skill_dir / "assets" / "template.txt").write_text("x", encoding="utf-8")
    (skill_dir / "notes").mkdir()
    (skill_dir / "notes" / "ignored.txt").write_text("ignore me", encoding="utf-8")

    skills = Skills(str(tmp_path))
    bundle = skills.get_doc("api-integration")
    assert bundle["files"] == [
        "assets/template.txt",
        "references/guide.md",
        "scripts/run.sh",
    ]


def test_read_file_returns_content_and_pages_by_default_max_chars(tmp_path: Path) -> None:
    skill_dir = _write_skill(
        tmp_path,
        "skill",
        name="reader",
        description="Read files",
        body="Body.",
    )
    (skill_dir / "references").mkdir()
    content_path = skill_dir / "references" / "data.txt"
    content_path.write_text("abcdef", encoding="utf-8")

    skills = Skills(str(tmp_path), max_file_chars=4)
    chunk, total_chars, has_more = skills.read_file("reader", "references/data.txt")
    assert chunk == "abcd"
    assert total_chars == 6
    assert has_more is True

    chunk2, total_chars2, has_more2 = skills.read_file("reader", "references/data.txt", offset=4)
    assert chunk2 == "ef"
    assert total_chars2 == 6
    assert has_more2 is False


def test_read_file_pages_full_file_across_three_pages(tmp_path: Path) -> None:
    skill_dir = _write_skill(
        tmp_path,
        "skill",
        name="reader",
        description="Read files",
        body="Body.",
    )
    (skill_dir / "references").mkdir()
    content_path = skill_dir / "references" / "big.txt"
    original = "".join(f"{i % 10}" for i in range(50000))
    content_path.write_text(original, encoding="utf-8")

    skills = Skills(str(tmp_path))
    page_size = 20000
    reconstructed = ""
    offset = 0
    pages_read = 0
    while True:
        chunk, total_chars, has_more = skills.read_file(
            "reader", "references/big.txt", offset=offset, max_chars=page_size
        )
        reconstructed += chunk
        pages_read += 1
        assert total_chars == 50000
        offset += len(chunk)
        if not has_more:
            break

    assert pages_read == 3
    assert reconstructed == original


def test_read_file_offset_beyond_end_returns_empty_chunk(tmp_path: Path) -> None:
    skill_dir = _write_skill(
        tmp_path,
        "skill",
        name="reader",
        description="Read files",
        body="Body.",
    )
    (skill_dir / "references").mkdir()
    content_path = skill_dir / "references" / "data.txt"
    content_path.write_text("abcdef", encoding="utf-8")

    skills = Skills(str(tmp_path))
    chunk, total_chars, has_more = skills.read_file("reader", "references/data.txt", offset=1000)
    assert chunk == ""
    assert total_chars == 6
    assert has_more is False


def test_read_file_rejects_negative_offset_and_non_positive_max_chars(
    tmp_path: Path,
) -> None:
    skill_dir = _write_skill(
        tmp_path,
        "skill",
        name="reader",
        description="Read files",
        body="Body.",
    )
    (skill_dir / "references").mkdir()
    content_path = skill_dir / "references" / "data.txt"
    content_path.write_text("abcdef", encoding="utf-8")

    skills = Skills(str(tmp_path))
    with pytest.raises(SkillsError, match="offset must be non-negative"):
        skills.read_file("reader", "references/data.txt", offset=-1)

    with pytest.raises(SkillsError, match="max_chars must be greater than zero"):
        skills.read_file("reader", "references/data.txt", max_chars=0)

    with pytest.raises(SkillsError, match="max_chars must be greater than zero"):
        skills.read_file("reader", "references/data.txt", max_chars=-5)


def test_read_file_rejects_traversal_absolute_and_missing_paths(tmp_path: Path) -> None:
    skill_dir = _write_skill(
        tmp_path,
        "skill",
        name="reader",
        description="Read files",
        body="Body.",
    )
    (skill_dir / "references").mkdir()
    (skill_dir / "references" / "ok.txt").write_text("ok", encoding="utf-8")

    skills = Skills(str(tmp_path))

    with pytest.raises(SkillsError, match="path traversal"):
        skills.read_file("reader", "../outside.txt")

    with pytest.raises(SkillsError, match="must be relative"):
        skills.read_file("reader", str((tmp_path / "absolute.txt").resolve()))

    with pytest.raises(SkillsError, match="not found"):
        skills.read_file("reader", "references/missing.txt")


def test_read_file_rejects_symlink_escape(tmp_path: Path) -> None:
    if not hasattr(os, "symlink"):
        pytest.skip("symlink not supported on this platform")

    skill_dir = _write_skill(
        tmp_path,
        "skill",
        name="reader",
        description="Read files",
        body="Body.",
    )
    (skill_dir / "references").mkdir()

    external = tmp_path / "external.txt"
    external.write_text("secret", encoding="utf-8")
    link = skill_dir / "references" / "outside.txt"
    link.symlink_to(external)

    skills = Skills(str(tmp_path))
    with pytest.raises(SkillsError, match="must stay within skill directory"):
        skills.read_file("reader", "references/outside.txt")


def test_read_file_reports_utf8_decode_errors(tmp_path: Path) -> None:
    skill_dir = _write_skill(
        tmp_path,
        "skill",
        name="reader",
        description="Read files",
        body="Body.",
    )
    (skill_dir / "assets").mkdir()
    binary_file = skill_dir / "assets" / "blob.bin"
    binary_file.write_bytes(b"\xff\xfe\x00")

    skills = Skills(str(tmp_path))
    with pytest.raises(SkillsError, match="UTF-8 decodable"):
        skills.read_file("reader", "assets/blob.bin")


def test_skills_has_no_execute_api(tmp_path: Path) -> None:
    _write_skill(
        tmp_path,
        "skill",
        name="alpha",
        description="Alpha description",
        body="Alpha body",
    )
    skills = Skills(str(tmp_path))
    assert not hasattr(skills, "execute")


def test_skill_diagnostic_codes_are_the_documented_set() -> None:
    """The codes are an operator-facing contract; a rename must break a test."""
    assert SKILL_DIAGNOSTIC_CODES == {
        "missing_name",
        "missing_description",
        "invalid_frontmatter",
        "unreadable",
        "duplicate_name",
        "name_mismatch",
    }


def test_broken_skills_produce_coded_diagnostics_without_failing_startup(tmp_path: Path) -> None:
    _write_skill(
        tmp_path,
        "valid",
        name="valid",
        description="Valid description",
        body="Valid body.",
    )

    missing_description = tmp_path / "no-description"
    missing_description.mkdir()
    (missing_description / "SKILL.md").write_text(
        "---\nname: no-description\n---\nBody\n",
        encoding="utf-8",
    )

    missing_name = tmp_path / "no-name"
    missing_name.mkdir()
    (missing_name / "SKILL.md").write_text(
        "---\ndescription: has no name\n---\nBody\n",
        encoding="utf-8",
    )

    bad_yaml = tmp_path / "bad-yaml"
    bad_yaml.mkdir()
    (bad_yaml / "SKILL.md").write_text(
        "---\nname: [unterminated\ndescription: bad\n---\nBody\n",
        encoding="utf-8",
    )

    no_frontmatter = tmp_path / "no-frontmatter"
    no_frontmatter.mkdir()
    (no_frontmatter / "SKILL.md").write_text("# no frontmatter\n", encoding="utf-8")

    unreadable = tmp_path / "not-utf8"
    unreadable.mkdir()
    (unreadable / "SKILL.md").write_bytes(b"---\nname: \xff\xfe\n---\nBody\n")

    not_a_mapping = tmp_path / "yaml-list"
    not_a_mapping.mkdir()
    (not_a_mapping / "SKILL.md").write_text("---\n- name: a\n---\nBody\n", encoding="utf-8")

    # A directory with no SKILL.md at all is not a broken skill, so it must not
    # show up as a diagnostic.
    (tmp_path / "not-a-skill").mkdir()

    skills = Skills(str(tmp_path))

    assert skills.index() == [{"name": "valid", "description": "Valid description"}]
    assert {(item.directory, item.code) for item in skills.diagnostics()} == {
        ("no-description", "missing_description"),
        ("no-name", "missing_name"),
        ("bad-yaml", "invalid_frontmatter"),
        ("no-frontmatter", "invalid_frontmatter"),
        ("not-utf8", "unreadable"),
        ("yaml-list", "invalid_frontmatter"),
    }
    assert {item.severity for item in skills.diagnostics()} == {"error"}
    assert all(item.code in SKILL_DIAGNOSTIC_CODES for item in skills.diagnostics())
    assert all(item.message for item in skills.diagnostics())
    assert all(item.path.endswith(item.directory) for item in skills.diagnostics())

    summary = skills.summary_line()
    assert summary.startswith("1 skill loaded, 6 skipped: ")
    assert "no-description (missing_description)" in summary
    assert "and 1 more" in summary


def test_skills_diagnostics_payload_is_json_safe(tmp_path: Path) -> None:
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "SKILL.md").write_text("---\nname: broken\n---\nBody\n", encoding="utf-8")

    payload = Skills(str(tmp_path)).diagnostics_payload()

    assert json.loads(json.dumps(payload)) == payload
    assert payload[0]["code"] == "missing_description"
    assert payload[0]["severity"] == "error"
    assert payload[0]["directory"] == "broken"


def test_duplicate_skill_name_is_skipped_with_a_duplicate_name_diagnostic(tmp_path: Path) -> None:
    _write_skill(
        tmp_path,
        "a-first",
        name="shared",
        description="First wins",
        body="First body.",
    )
    _write_skill(
        tmp_path,
        "b-second",
        name="shared",
        description="Second loses",
        body="Second body.",
    )

    skills = Skills(str(tmp_path))

    assert skills.index() == [{"name": "shared", "description": "First wins"}]
    codes = [(item.directory, item.code, item.severity) for item in skills.diagnostics()]
    assert ("b-second", "duplicate_name", "error") in codes
    assert "b-second (duplicate_name)" in skills.summary_line()


def test_name_mismatch_is_a_warning_and_the_skill_still_loads(tmp_path: Path) -> None:
    _write_skill(
        tmp_path,
        "alpha-dir",
        name="alpha",
        description="Alpha description",
        body="Alpha body.",
    )

    skills = Skills(str(tmp_path))

    assert skills.has("alpha")
    assert [item.code for item in skills.diagnostics()] == ["name_mismatch"]
    assert skills.diagnostics()[0].severity == "warning"
    summary = skills.summary_line()
    assert summary.startswith("1 skill loaded, 0 skipped;")
    assert "1 warning: alpha-dir (name_mismatch)" in summary


def test_summary_line_reports_a_clean_load(tmp_path: Path) -> None:
    _write_skill(tmp_path, "one", name="one", description="One", body="Body.")
    _write_skill(tmp_path, "two", name="two", description="Two", body="Body.")

    skills = Skills(str(tmp_path))

    assert skills.summary_line() == "2 skills loaded, 0 skipped."
    assert skills.diagnostics() == []
    assert not skills.has("three")
