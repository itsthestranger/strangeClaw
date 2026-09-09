#!/bin/sh
# run_tests.sh [dir]
#
# Detect and run the project's test suite: pytest for Python, jest/vitest/
# mocha (falling back to `npm test`) for Node, `go test ./...` for Go,
# `cargo test` for Rust. Prints the raw runner output, then a concise
# failure summary (FAILED/Error/panic lines, deduplicated), and exits with
# the runner's own status. Exits 2 with a clear message, without running
# anything, when no runner can be detected.

set -eu

DIR="${1:-.}"

if [ ! -d "$DIR" ]; then
  echo "run_tests.sh: not a directory: $DIR" >&2
  exit 2
fi

cd "$DIR"

RUNNER=""
CMD=""

if [ -f pyproject.toml ] || [ -f setup.py ] || [ -f requirements.txt ] || [ -f pytest.ini ]; then
  if command -v pytest >/dev/null 2>&1; then
    RUNNER="pytest"
    CMD="pytest"
  elif python3 -m pytest --version >/dev/null 2>&1; then
    RUNNER="pytest"
    CMD="python3 -m pytest"
  fi
fi

if [ -z "$RUNNER" ] && [ -f package.json ]; then
  if grep -q '"vitest"' package.json 2>/dev/null; then
    RUNNER="vitest"
    CMD="npx vitest run"
  elif grep -q '"jest"' package.json 2>/dev/null; then
    RUNNER="jest"
    CMD="npx jest"
  elif grep -q '"mocha"' package.json 2>/dev/null; then
    RUNNER="mocha"
    CMD="npx mocha"
  elif grep -Eq '"test"[[:space:]]*:' package.json 2>/dev/null; then
    RUNNER="npm-test"
    CMD="npm test"
  fi
fi

if [ -z "$RUNNER" ] && [ -f go.mod ]; then
  RUNNER="go-test"
  CMD="go test ./..."
fi

if [ -z "$RUNNER" ] && [ -f Cargo.toml ]; then
  RUNNER="cargo-test"
  CMD="cargo test"
fi

if [ -z "$RUNNER" ]; then
  echo "run_tests.sh: no test runner detected in $(pwd)" >&2
  echo "run_tests.sh: looked for pyproject.toml/setup.py/requirements.txt/pytest.ini (pytest)," >&2
  echo "run_tests.sh: package.json (jest/vitest/mocha/npm test), go.mod (go test), Cargo.toml (cargo test)." >&2
  exit 2
fi

echo "run_tests.sh: detected ${RUNNER}; running: ${CMD}" >&2

set +e
OUTPUT="$($CMD 2>&1)"
STATUS=$?
set -e

printf '%s\n' "$OUTPUT"

echo "--- failure summary ---"
FAILURE_LINES="$(printf '%s\n' "$OUTPUT" | grep -E 'FAILED|Error|error:|panic:' | sort -u || true)"
if [ -n "$FAILURE_LINES" ]; then
  printf '%s\n' "$FAILURE_LINES"
else
  echo "(no FAILED/Error/panic lines found in output)"
fi

exit "$STATUS"
