# Dependency Management Inside The Sandbox

The sandbox has no `sudo` and dependency changes are not reversible the way
an edit is (an installed package can run arbitrary code at install time) --
treat adding or upgrading a dependency as a more careful operation than
editing a source file.

## Rules
- **Never pipe a remote script into a shell.** No `curl ... | sh`,
  `wget -O- ... | bash`, or any variant. If a tool's own install
  instructions suggest this, use the package manager's normal install path
  instead (`pip install`, `npm install`, the OS package manager already
  configured in the rootfs) or report that the tool isn't available rather
  than fetching and executing an unreviewed script.
- **Never `sudo`.** It isn't available, and reaching for it is a sign the
  install is targeting a system location it shouldn't be -- redirect into a
  project-local venv/`node_modules` instead.
- **Always install into an isolated environment, never system-wide:**
  - Python: a virtualenv (`.venv`) for the project -- `python3 -m venv
    .venv && .venv/bin/pip install ...`. If one already exists, use it;
    don't create a second one alongside it.
  - Node: `npm`/`yarn`/`pnpm install` already installs into the project's
    own `node_modules`; there is nothing extra to do, just use the package
    manager the lockfile implies (see `references/toolchains.md`).
  - Go and Rust dependencies are always project-local (`go.sum`,
    `Cargo.lock`) by design; no separate isolation step is needed.
- **Respect the lockfile.** Add one dependency, then update the lockfile
  through the package manager's normal command (`pip freeze` into a
  requirements file only if the project already works that way,
  `npm install <pkg>` which updates `package-lock.json` itself, `go get` +
  `go mod tidy`, `cargo add`). Don't hand-edit a lockfile.
- **Pin, don't float, in a committed change.** An unpinned `>=` range is
  fine for exploratory work in the sandbox, but a dependency addition that
  will be committed should pin (or accept the existing project's pinning
  convention) so the build is reproducible later.

## When installation needs network access the sandbox doesn't have
Report inability rather than working around it (see the skill format's "No
Permissions Rule" -- a skill cannot grant network access that isn't already
configured). Check first whether the dependency is already vendored or
cached locally (a wheel already in a local index, a `node_modules` already
populated) before concluding it's unreachable.
