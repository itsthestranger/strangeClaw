#!/usr/bin/env bash
# patch_out.sh -- code checkpoint: commit WIP onto a dedicated checkpoint
# branch and export a patch series into an output directory, without
# disturbing the branch the caller started on.
#
# Usage: patch_out.sh [--repo <dir>] [--out <dir>] [--base <ref>]
#
# Behaviour:
#   - Any uncommitted work (staged, unstaged, or untracked) in <repo> is
#     committed onto a new branch named checkpoint/<UTC timestamp>. That
#     commit never lands on the branch the caller was on: the script checks
#     back out to the caller's original branch (or commit, if detached)
#     before exiting, so the original branch ends up checked out with a
#     CLEAN working tree -- the WIP now lives only on the checkpoint branch
#     and in the exported patch files, not as loose changes in the tree.
#   - `git format-patch <base>..HEAD` (evaluated against the checkpoint
#     branch when one was created, else against the current HEAD) writes one
#     patch file per commit into <out>/<UTC timestamp>/.
#   - <base> defaults to the branch's configured upstream if one exists,
#     else the repository's root commit (the first commit ever made,
#     reachable from HEAD).
#   - <out> defaults to ${OUTPUT_DIR:-/output}/checkpoints.
#   - Exits non-zero with a clear message on stderr if <repo> is not a git
#     repository, or if there is nothing to checkpoint (a clean working tree
#     with no commits ahead of <base>).
#
# If the repository has no user.name/user.email configured (local or
# global -- e.g. a bare VM), the commit that captures WIP is made with a
# fallback identity supplied via `git -c` flags for that one invocation only;
# repo and global config are never written.

set -euo pipefail

REPO="$(pwd)"
OUT="${OUTPUT_DIR:-/output}/checkpoints"
BASE=""

usage() {
  echo "Usage: patch_out.sh [--repo <dir>] [--out <dir>] [--base <ref>]" >&2
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --repo)
      REPO="${2:?--repo requires a value}"
      shift 2
      ;;
    --out)
      OUT="${2:?--out requires a value}"
      shift 2
      ;;
    --base)
      BASE="${2:?--base requires a value}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "patch_out.sh: unknown argument: $1" >&2
      usage
      exit 1
      ;;
  esac
done

GIT=(git -C "$REPO")

if ! "${GIT[@]}" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "patch_out.sh: not a git repository: $REPO" >&2
  exit 1
fi

# Fallback identity, used only for the WIP commit and only when neither
# local nor global identity is configured.
FALLBACK_NAME="strangeclaw-checkpoint"
FALLBACK_EMAIL="checkpoint@strangeclaw.local"
if "${GIT[@]}" config user.name >/dev/null 2>&1 && "${GIT[@]}" config user.email >/dev/null 2>&1; then
  COMMIT_GIT=("${GIT[@]}")
else
  COMMIT_GIT=(git -c "user.name=${FALLBACK_NAME}" -c "user.email=${FALLBACK_EMAIL}" -C "$REPO")
fi

TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"

if [ -z "$BASE" ]; then
  if UPSTREAM="$("${GIT[@]}" rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null)"; then
    BASE="$UPSTREAM"
  else
    BASE="$("${GIT[@]}" rev-list --max-parents=0 HEAD | tail -n1)"
  fi
fi

ORIGINAL_POINT="$("${GIT[@]}" symbolic-ref -q --short HEAD || true)"
if [ -z "$ORIGINAL_POINT" ]; then
  ORIGINAL_POINT="$("${GIT[@]}" rev-parse HEAD)"
fi

HAS_CHANGES=1
if "${GIT[@]}" diff --quiet && "${GIT[@]}" diff --cached --quiet \
  && [ -z "$("${GIT[@]}" ls-files --others --exclude-standard)" ]; then
  HAS_CHANGES=0
fi

CHECKPOINT_BRANCH="checkpoint/${TIMESTAMP}"
SUFFIX=0
while "${GIT[@]}" show-ref --verify --quiet "refs/heads/${CHECKPOINT_BRANCH}"; do
  SUFFIX=$((SUFFIX + 1))
  CHECKPOINT_BRANCH="checkpoint/${TIMESTAMP}-${SUFFIX}"
done

if [ "$HAS_CHANGES" -eq 1 ]; then
  "${GIT[@]}" checkout -q -b "$CHECKPOINT_BRANCH"
  "${GIT[@]}" add -A
  "${COMMIT_GIT[@]}" commit -q -m "checkpoint: WIP snapshot ${TIMESTAMP}"
  HEAD_REF="$CHECKPOINT_BRANCH"
else
  HEAD_REF="$("${GIT[@]}" rev-parse HEAD)"
fi

AHEAD_COUNT="$("${GIT[@]}" rev-list --count "${BASE}..${HEAD_REF}")"

if [ "$AHEAD_COUNT" -eq 0 ]; then
  if [ "$HAS_CHANGES" -eq 1 ]; then
    "${GIT[@]}" checkout -q "$ORIGINAL_POINT"
    "${GIT[@]}" branch -q -D "$CHECKPOINT_BRANCH"
  fi
  echo "patch_out.sh: nothing to checkpoint (clean tree, no commits ahead of ${BASE})" >&2
  exit 1
fi

OUT_SUBDIR="${OUT}/${TIMESTAMP}"
mkdir -p "$OUT_SUBDIR"

PRODUCED="$("${GIT[@]}" format-patch --output-directory "$OUT_SUBDIR" "${BASE}..${HEAD_REF}")"

if [ "$HAS_CHANGES" -eq 1 ]; then
  "${GIT[@]}" checkout -q "$ORIGINAL_POINT"
fi

echo "$PRODUCED"
