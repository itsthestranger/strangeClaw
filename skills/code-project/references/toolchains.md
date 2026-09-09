# Toolchain Notes

Read the section matching `detect_toolchain.sh`'s `language` field. These are
house conventions and gotchas, not a language tutorial.

## python

- `build: setuptools` and `build: poetry` both mean "there is a
  `pyproject.toml`"; only the dependency-management commands differ (see
  `references/dependencies.md`). `build: pip` means a bare `requirements.txt`
  with no `pyproject.toml` -- an older-style project.
- `layout: src` (a `src/` directory present) needs the package installed (or
  `pythonpath`/`PYTHONPATH` pointed at `src/`) before imports resolve;
  `layout: flat` usually just works from the repo root. `scripts/
  init_python_project.sh`'s scaffold sets `[tool.pytest.ini_options]
  pythonpath = ["src"]` for exactly this reason -- copy that pattern into an
  existing `src`-layout project that lacks it rather than fighting `ModuleNotFoundError`.
- Always run inside this project's own virtualenv (`.venv` if the repo has
  one, otherwise create one -- see `references/dependencies.md`). Never
  install into the system Python.
- `test_runner: pytest` is detected from a `pytest` mention in
  `pyproject.toml`/`requirements.txt`, a `pytest.ini`, or a `[tool:pytest]`
  section in `setup.cfg`. If none of those exist but there's a `tests/`
  directory of `test_*.py` files, pytest will likely still work -- just run
  `scripts/run_tests.sh` and let it try.

## node

- `build: yarn` / `pnpm` / `npm` is read off the lockfile
  (`yarn.lock`/`pnpm-lock.yaml`/`package-lock.json`), not off `package.json`
  alone -- use the same package manager the lockfile implies. Installing with
  a different one produces a second, inconsistent lockfile.
- `test_runner` is read from `package.json`'s dependencies and `scripts.test`;
  `vitest` and `jest` both usually run via `npx <runner>` (or the project's
  own `scripts.test`), `mocha` likewise. When only `scripts.test` matches with
  no recognized runner name, `npm test` is the right invocation.
- `npx` may need network access to fetch a tool that is not already in
  `node_modules`; if the sandbox has no network, prefer `npm test` (which
  runs whatever the project's own script already resolves to) over inventing
  an `npx` invocation for a tool that isn't installed.

## go

- `test_runner: go-test` always means `go test ./...` from the module root
  (where `go.mod` lives) -- this is the one toolchain where the runner is not
  optional/configurable per-project.
- Go modules are content-addressed and version-locked via `go.sum`; adding a
  dependency is `go get <module>@<version>` followed by `go mod tidy`, never
  hand-editing `go.mod`.

## rust

- `test_runner: cargo-test` always means `cargo test` from the crate (or
  workspace) root where `Cargo.toml` lives.
- `Cargo.lock` pins the dependency graph; commit it for a binary/application
  crate, and treat any `cargo update` as a deliberate, reviewed step, not a
  side effect of adding one dependency.

## make

- `language: make` only fires when none of the more specific markers
  (`pyproject.toml`, `package.json`, `go.mod`, `Cargo.toml`) are present --
  it means "there's a Makefile wrapping *something*, and detection couldn't
  tell what." Read the `Makefile` itself before running anything; look for a
  `test` target (`make test`) and treat unfamiliar targets (`install`,
  `deploy`, anything invoking `sudo` or `curl`) as out of scope for a
  detect-and-test loop -- see `references/dependencies.md` for why blind
  `curl | sh`-style targets are refused.
