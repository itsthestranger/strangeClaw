"""Regression test for the Fire default file roots not existing in the guest (K2.26).

`agent/files.py` defines `FIRE_DEFAULT_ROOTS` as `/output`, `/workspace`, and
`/tmp/strangeclaw-work` -- the directories the file tools (`file_read`,
`list_dir`, `file_write`, `file_edit`) and `shell`/`shell_start`'s `workdir`
are allowed to touch inside the Fire guest. The guest image only ever created
`/output`: `firecracker/rootfs/Dockerfile` and `firecracker/rootfs/entrypoint.sh`
both `mkdir -p`'d it alone, so `/workspace` and `/tmp/strangeclaw-work` did not
exist at boot even though `docs/fire-mode.md` and `docs/security-notes/K2.md`
promised they did. The first `file_write` to `/workspace/x`, or a `workdir` of
`/workspace` or `/tmp/strangeclaw-work`, failed on a path the docs said was a
fixed guest mount point.

This test defends against a regression of either root going missing again: it
asserts every entry of `agent.files.FIRE_DEFAULT_ROOTS` (imported, not
hard-coded, so a new default root without a matching `mkdir` fails the test)
appears as an argument of a `mkdir -p` invocation in
`firecracker/rootfs/entrypoint.sh`, and that `/output` and `/workspace` appear
in a `mkdir -p` invocation in `firecracker/rootfs/Dockerfile` (the image itself
does not need `/tmp/strangeclaw-work`, since `/tmp` contents in an image are
unreliable -- the entrypoint alone is responsible for that root).
"""

from __future__ import annotations

import re
from pathlib import Path

from agent.files import FIRE_DEFAULT_ROOTS

REPO_ROOT = Path(__file__).resolve().parents[2]
ENTRYPOINT = REPO_ROOT / "firecracker" / "rootfs" / "entrypoint.sh"
DOCKERFILE = REPO_ROOT / "firecracker" / "rootfs" / "Dockerfile"

# A `mkdir -p` invocation's arguments, tolerant of shell quoting such as
# `"${RUN_DIR}"` and of the line continuing with a trailing backslash.
_MKDIR_P_RUN = re.compile(r"mkdir\s+-p\s+((?:[^\n\\]|\\\n)*)")


def _mkdir_p_argument_sets(text: str) -> list[set[str]]:
    """Every `mkdir -p` invocation's arguments, one set of bare paths per call.

    Each argument is unquoted (surrounding `"` stripped) so a literal path and
    its quoted spelling compare equal; this only needs to recognise plain
    directory arguments, not resolve shell variables.
    """
    argument_sets: list[set[str]] = []
    for match in _MKDIR_P_RUN.finditer(text):
        raw_arguments = match.group(1).replace("\\\n", " ")
        arguments = {token.strip('"') for token in raw_arguments.split()}
        argument_sets.append(arguments)
    return argument_sets


def test_fire_default_roots_are_all_created_by_the_guest_entrypoint() -> None:
    text = ENTRYPOINT.read_text(encoding="utf-8")
    argument_sets = _mkdir_p_argument_sets(text)
    assert argument_sets, "expected at least one `mkdir -p` invocation in entrypoint.sh"

    all_arguments: set[str] = set()
    for arguments in argument_sets:
        all_arguments |= arguments

    missing = [root for root in FIRE_DEFAULT_ROOTS if root not in all_arguments]
    assert not missing, (
        f"firecracker/rootfs/entrypoint.sh does not `mkdir -p` these "
        f"agent.files.FIRE_DEFAULT_ROOTS entries: {missing}. The file tools and "
        "shell/shell_start workdir will fail on a path the docs promise exists "
        "at boot."
    )


def test_dockerfile_creates_output_and_workspace_mount_points() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    argument_sets = _mkdir_p_argument_sets(text)
    assert argument_sets, "expected at least one `mkdir -p` invocation in the Dockerfile"

    all_arguments: set[str] = set()
    for arguments in argument_sets:
        all_arguments |= arguments

    for root in ("/output", "/workspace"):
        assert root in all_arguments, (
            f"firecracker/rootfs/Dockerfile does not `mkdir -p` {root!r}, so the "
            "mount point would not exist in the image even before the entrypoint "
            "runs."
        )
