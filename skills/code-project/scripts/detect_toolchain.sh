#!/bin/sh
# detect_toolchain.sh [dir]
#
# Detect a project's language, build system, test runner, and layout from
# the files present on disk -- never assume. Prints exactly one JSON object
# to stdout:
#
#   {"language": ..., "build": ..., "test_runner": ..., "layout": ..., "markers": [...]}
#
# Every value comes from a fixed vocabulary, so the output is built with
# printf rather than a JSON library (none is guaranteed to be on PATH):
#
#   language:    python | node | go | rust | make | unknown
#   build:       poetry | setuptools | pip | yarn | pnpm | npm | go-modules |
#                cargo | make | unknown
#   test_runner: pytest | jest | vitest | mocha | npm-test | go-test |
#                cargo-test | none
#   layout:      src | flat | unknown
#   markers:     the marker filenames that were found, sorted by discovery
#
# Detection order when multiple markers are present: python takes priority
# over node, node over go, go over rust, rust over a bare Makefile. This
# matches the common case of a Makefile wrapping a project written in one
# of the other languages.
#
# No network access, no writes -- read-only detection.

set -eu

DIR="${1:-.}"

if [ ! -d "$DIR" ]; then
  echo "detect_toolchain.sh: not a directory: $DIR" >&2
  exit 1
fi

MARKERS=""

add_marker() {
  MARKERS="${MARKERS}${MARKERS:+ }$1"
}

has_file() {
  [ -f "$DIR/$1" ]
}

has_dir() {
  [ -d "$DIR/$1" ]
}

LANGUAGE="unknown"
BUILD="unknown"
TEST_RUNNER="none"

if has_file pyproject.toml || has_file setup.py || has_file requirements.txt; then
  LANGUAGE="python"

  if has_file pyproject.toml; then
    add_marker pyproject.toml
    if grep -q '\[tool\.poetry\]' "$DIR/pyproject.toml" 2>/dev/null; then
      BUILD="poetry"
    else
      BUILD="setuptools"
    fi
    if grep -q 'pytest' "$DIR/pyproject.toml" 2>/dev/null; then
      TEST_RUNNER="pytest"
    fi
  fi

  if has_file setup.py; then
    add_marker setup.py
    [ "$BUILD" = "unknown" ] && BUILD="setuptools"
  fi

  if has_file requirements.txt; then
    add_marker requirements.txt
    [ "$BUILD" = "unknown" ] && BUILD="pip"
    if grep -qi 'pytest' "$DIR/requirements.txt" 2>/dev/null; then
      TEST_RUNNER="pytest"
    fi
  fi

  if has_file pytest.ini; then
    add_marker pytest.ini
    TEST_RUNNER="pytest"
  fi

  if has_file setup.cfg && grep -q '\[tool:pytest\]' "$DIR/setup.cfg" 2>/dev/null; then
    add_marker setup.cfg
    TEST_RUNNER="pytest"
  fi

elif has_file package.json; then
  LANGUAGE="node"
  add_marker package.json

  if has_file yarn.lock; then
    BUILD="yarn"
    add_marker yarn.lock
  elif has_file pnpm-lock.yaml; then
    BUILD="pnpm"
    add_marker pnpm-lock.yaml
  elif has_file package-lock.json; then
    BUILD="npm"
    add_marker package-lock.json
  else
    BUILD="npm"
  fi

  if grep -q '"vitest"' "$DIR/package.json" 2>/dev/null; then
    TEST_RUNNER="vitest"
  elif grep -q '"jest"' "$DIR/package.json" 2>/dev/null; then
    TEST_RUNNER="jest"
  elif grep -q '"mocha"' "$DIR/package.json" 2>/dev/null; then
    TEST_RUNNER="mocha"
  elif grep -Eq '"test"[[:space:]]*:' "$DIR/package.json" 2>/dev/null; then
    TEST_RUNNER="npm-test"
  fi

elif has_file go.mod; then
  LANGUAGE="go"
  add_marker go.mod
  BUILD="go-modules"
  TEST_RUNNER="go-test"

elif has_file Cargo.toml; then
  LANGUAGE="rust"
  add_marker Cargo.toml
  BUILD="cargo"
  TEST_RUNNER="cargo-test"

elif has_file Makefile || has_file makefile; then
  LANGUAGE="make"
  add_marker Makefile
  BUILD="make"
fi

LAYOUT="unknown"
if [ "$LANGUAGE" != "unknown" ]; then
  if has_dir src; then
    LAYOUT="src"
  else
    LAYOUT="flat"
  fi
fi

JSON_MARKERS=""
if [ -n "$MARKERS" ]; then
  FIRST=1
  for marker in $MARKERS; do
    if [ "$FIRST" -eq 1 ]; then
      JSON_MARKERS="\"$marker\""
      FIRST=0
    else
      JSON_MARKERS="${JSON_MARKERS},\"$marker\""
    fi
  done
fi

printf '{"language": "%s", "build": "%s", "test_runner": "%s", "layout": "%s", "markers": [%s]}\n' \
  "$LANGUAGE" "$BUILD" "$TEST_RUNNER" "$LAYOUT" "$JSON_MARKERS"
