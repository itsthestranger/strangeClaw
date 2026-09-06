"""Guard test for the guest module manifest in firecracker/rootfs/Dockerfile.

The guest image copies a hand-enumerated list of ``agent/*.py`` files via a
single (possibly backslash-continued) ``COPY`` instruction. A new guest
module that isn't added to that ``COPY`` line will import fine under Yolo
(which runs against the full repo) but silently fail to import under Fire
(which runs inside the guest rootfs) -- this test catches that class of bug
by asserting the ``COPY`` line's file list always matches the actual set of
``agent/*.py`` files, minus the files that are intentionally host-only.
"""

from __future__ import annotations

import re
from glob import glob
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = REPO_ROOT / "firecracker" / "rootfs" / "Dockerfile"

# agent/llm.py is intentionally host-only: it is the direct LiteLLM client,
# and LiteLLM (and its transitive dependencies) is deliberately not
# installed in the guest venv -- guest code talks to the LLM through the
# host's llm_proxy/broker services instead. See the Dockerfile comment
# directly above the COPY instruction.
EXPECTED_HOST_ONLY = {"agent/llm.py"}


def _copied_agent_paths() -> set[str]:
    """Parse the Dockerfile's COPY instruction for agent/*.py into ./agent/.

    Handles both a single-line COPY and one continued across multiple
    lines with trailing backslashes, which is how the real Dockerfile
    writes it.
    """
    text = DOCKERFILE.read_text(encoding="utf-8")
    lines = text.splitlines()

    copied: set[str] | None = None
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith("COPY agent/"):
            continue

        # Collect this logical instruction, following backslash continuations.
        instruction_lines = [line]
        cursor = index
        while instruction_lines[-1].rstrip().endswith("\\"):
            cursor += 1
            instruction_lines.append(lines[cursor])
        instruction = " ".join(part.rstrip("\\").strip() for part in instruction_lines)

        # Instruction is "COPY <src...> <dest>"; drop the COPY keyword and
        # the final destination argument.
        tokens = instruction.split()
        assert tokens[0] == "COPY"
        sources = tokens[1:-1]

        agent_py_sources = {src for src in sources if re.fullmatch(r"agent/[^/]+\.py", src)}
        if agent_py_sources:
            copied = agent_py_sources
            break

    assert copied is not None, "no COPY instruction copying agent/*.py files was found"
    return copied


def test_dockerfile_copy_matches_agent_py_files_minus_host_only() -> None:
    all_agent_py = {p.replace("\\", "/") for p in glob("agent/*.py")}
    assert all_agent_py, "expected to find agent/*.py files from the repo root"

    expected = sorted(all_agent_py - EXPECTED_HOST_ONLY)
    copied = sorted(_copied_agent_paths())

    assert copied == expected, (
        "firecracker/rootfs/Dockerfile's agent/*.py COPY instruction is out of "
        f"sync with the files under agent/. Dockerfile copies {copied}, but "
        f"expected {expected} (all agent/*.py files minus host-only "
        f"{sorted(EXPECTED_HOST_ONLY)}). Update the COPY instruction in "
        "firecracker/rootfs/Dockerfile."
    )


def test_llm_py_is_the_only_host_only_exclusion() -> None:
    # Documents/verifies the claim in EXPECTED_HOST_ONLY's docstring: the
    # current Dockerfile excludes exactly agent/llm.py, and nothing else,
    # from the agent/*.py COPY line.
    all_agent_py = {p.replace("\\", "/") for p in glob("agent/*.py")}
    copied = _copied_agent_paths()
    excluded = all_agent_py - copied
    assert excluded == EXPECTED_HOST_ONLY
