#!/bin/sh
# init_python_project.sh <dir> [package_name]
#
# Scaffold a minimal src-layout Python project for a fresh start (only run
# this when scripts/detect_toolchain.sh finds no existing toolchain in
# <dir>):
#
#   <dir>/pyproject.toml       -- from assets/pyproject.toml, {{PACKAGE}} substituted
#   <dir>/.gitignore           -- from assets/gitignore
#   <dir>/src/<pkg>/__init__.py
#   <dir>/tests/test_smoke.py
#
# <package_name> defaults to <dir>'s basename, lowercased and with every
# character outside [a-z0-9_] turned into an underscore, so the result is
# always a legal Python module name. `git init` runs afterward if git is on
# PATH; its absence (or failure) is not an error -- scaffolding without
# version control is still useful.

set -eu

usage() {
  echo "Usage: init_python_project.sh <dir> [package_name]" >&2
}

if [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then
  usage
  exit 1
fi

TARGET_DIR="$1"

sanitize_package_name() {
  name="$(printf '%s' "$1" | tr 'A-Z' 'a-z' | sed 's/[^a-z0-9_]/_/g')"
  case "$name" in
    "")
      name="project"
      ;;
    [0-9]*)
      name="_${name}"
      ;;
  esac
  printf '%s' "$name"
}

if [ "$#" -eq 2 ]; then
  PACKAGE="$(sanitize_package_name "$2")"
else
  PACKAGE="$(sanitize_package_name "$(basename "$TARGET_DIR")")"
fi

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
ASSETS_DIR="${SCRIPT_DIR}/../assets"

if [ ! -f "${ASSETS_DIR}/pyproject.toml" ] || [ ! -f "${ASSETS_DIR}/gitignore" ]; then
  echo "init_python_project.sh: missing bundled assets under ${ASSETS_DIR}" >&2
  exit 1
fi

mkdir -p "${TARGET_DIR}/src/${PACKAGE}" "${TARGET_DIR}/tests"

sed "s/{{PACKAGE}}/${PACKAGE}/g" "${ASSETS_DIR}/pyproject.toml" > "${TARGET_DIR}/pyproject.toml"
cp "${ASSETS_DIR}/gitignore" "${TARGET_DIR}/.gitignore"

cat > "${TARGET_DIR}/src/${PACKAGE}/__init__.py" <<EOF
"""${PACKAGE} package, scaffolded by the code-project skill."""

__version__ = "0.1.0"
EOF

cat > "${TARGET_DIR}/tests/test_smoke.py" <<EOF
"""Smoke test: the scaffolded package imports and reports its version."""

from ${PACKAGE} import __version__


def test_imports_and_has_version() -> None:
    assert __version__
EOF

if command -v git >/dev/null 2>&1; then
  if [ ! -d "${TARGET_DIR}/.git" ]; then
    git init -q "${TARGET_DIR}" || true
  fi
fi

echo "${TARGET_DIR}"
