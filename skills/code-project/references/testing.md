# Testing

## Running the suite
Prefer `scripts/run_tests.sh [dir]` over hand-rolling a runner invocation --
it already picks the right command for the detected toolchain and gives you
a raw-output-plus-failure-summary shape that is easy to scan. Only bypass it
when you need runner-specific flags it doesn't pass through (a `-k` filter
to isolate one test, `--maxfail=1` to stop at the first failure, `-x`, a
single test file path). In that case, first read what `run_tests.sh` would
have run for this project (rerun it once and check the `run_tests.sh:
detected ...; running: ...` line on stderr) and add flags to that same
command rather than guessing an equivalent.

## Interpreting output
- **Exit code first.** `run_tests.sh` exits with the runner's own status:
  `0` is a real pass, anything else is a real failure. Do not infer success
  from the presence of the word "passed" somewhere in scrollback -- a
  runner can print a misleading summary line inside a larger failing run
  (a fixture teardown error after all tests "pass," for instance).
- **The failure summary is a starting point, not the full picture.** It's a
  grep for `FAILED`/`Error`/`error:`/`panic:`, deduplicated -- useful for
  spotting *which* tests failed at a glance, but the actual assertion
  message, traceback, or diff is in the raw output above it. Read that
  before forming a hypothesis.
- **A flaky test is still a signal.** Do not re-run until green and move on.
  Re-run once to confirm it's actually order- or timing-dependent, then
  either fix the flakiness (usually a shared-state or ordering bug) or, if
  it's clearly pre-existing and unrelated to the current change, say so
  explicitly rather than silently skipping it.

## What "done" means
A change is not finished when the file you edited "looks right" -- it's
finished when `scripts/run_tests.sh` exits `0` on the whole suite the
project defines (its default `testpaths`/test discovery), not just the one
test file you were staring at. Running a narrower filter while iterating is
fine; the last check before reporting done should be the full run.
