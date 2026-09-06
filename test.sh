#!/usr/bin/env bash
# Hermetic, keyless test runner for strangeClaw.
#
# Runs pytest under a hand-enumerated environment allowlist so tests cannot
# accidentally pick up live credentials or state from ~/.strangeclaw. See
# docs/setup.md and Agents.md for the standard invocation.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd -P)"
MARKER_NAME=".strangeclaw-test-root"

# guarded_cleanup <path>
#
# Recursively removes <path>, but only if it contains our ownership marker
# file. This exists so a runaway or buggy invocation can never rm -rf an
# arbitrary path (including a real $HOME). Prints an error and returns
# non-zero instead of deleting when the marker is missing.
guarded_cleanup() {
  local target="$1"

  if [[ -z "${target}" ]]; then
    echo "guarded_cleanup: no path given" >&2
    return 1
  fi

  if [[ ! -e "${target}" ]]; then
    # Nothing to clean up; treat as success.
    return 0
  fi

  if [[ ! -d "${target}" ]]; then
    echo "guarded_cleanup: refusing to remove non-directory '${target}'" >&2
    return 1
  fi

  if [[ ! -f "${target}/${MARKER_NAME}" ]]; then
    echo "guarded_cleanup: refusing to rm -rf '${target}': missing ${MARKER_NAME} marker" >&2
    return 1
  fi

  rm -rf -- "${target}"
}

# --cleanup <path> subcommand: run only the guarded delete and exit with its
# status. This lets a test prove the guard works without running pytest.
if [[ "${1:-}" == "--cleanup" ]]; then
  if [[ $# -ne 2 ]]; then
    echo "usage: $0 --cleanup <path>" >&2
    exit 1
  fi
  guarded_cleanup "$2"
  exit $?
fi

# Parse our own flags out of the argument list; everything else passes
# through to pytest untouched.
LIVE_TESTS=0
PYTEST_ARGS=()
for arg in "$@"; do
  if [[ "${arg}" == "--live" ]]; then
    LIVE_TESTS=1
  else
    PYTEST_ARGS+=("${arg}")
  fi
done

TEST_ROOT="$(mktemp -d)"
TOKEN="$(od -An -N16 -tx1 /dev/urandom 2>/dev/null | tr -d ' \n' || echo "$$-$RANDOM-$RANDOM")"
echo "${TOKEN}" > "${TEST_ROOT}/${MARKER_NAME}"

mkdir -p \
  "${TEST_ROOT}/home" \
  "${TEST_ROOT}/tmp" \
  "${TEST_ROOT}/xdg/config" \
  "${TEST_ROOT}/xdg/cache" \
  "${TEST_ROOT}/xdg/data" \
  "${TEST_ROOT}/xdg/state"

cleanup() {
  guarded_cleanup "${TEST_ROOT}"
}
trap cleanup EXIT

ENV_ARGS=(
  "PATH=${PATH}"
  "HOME=${TEST_ROOT}/home"
  "TMPDIR=${TEST_ROOT}/tmp"
  "XDG_CONFIG_HOME=${TEST_ROOT}/xdg/config"
  "XDG_CACHE_HOME=${TEST_ROOT}/xdg/cache"
  "XDG_DATA_HOME=${TEST_ROOT}/xdg/data"
  "XDG_STATE_HOME=${TEST_ROOT}/xdg/state"
  "LANG=C"
  "LC_ALL=C"
  "TZ=UTC"
  "GIT_CONFIG_NOSYSTEM=1"
  "GIT_TERMINAL_PROMPT=0"
  "AWS_EC2_METADATA_DISABLED=true"
  "PYTHONDONTWRITEBYTECODE=1"
  "STRANGECLAW_TEST_ROOT=${TEST_ROOT}"
)

if [[ "${LIVE_TESTS}" -eq 1 ]]; then
  ENV_ARGS+=("STRANGECLAW_LIVE_TESTS=1")
fi

set +e
(
  # Run from the script's own directory so pytest resolves its config and
  # any relative test paths against the repo, regardless of the caller's cwd.
  cd "${SCRIPT_DIR}" && \
  env -i "${ENV_ARGS[@]}" "${SCRIPT_DIR}/.venv/bin/python" -m pytest "${PYTEST_ARGS[@]}"
)
status=$?
set -e

exit "${status}"
