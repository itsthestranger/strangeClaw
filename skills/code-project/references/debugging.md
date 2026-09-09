# Debugging: Reproduce -> Isolate -> Hypothesize -> Fix

When `scripts/run_tests.sh` (or a build) fails, resist the urge to start
editing on the first plausible-looking line. Work the loop in order --
each stage's output is what the next stage needs.

## 1. Reproduce
Get the failure happening on demand, minimally:
- Re-run the exact failing case alone (a single test id, a single build
  target) rather than the whole suite, so each iteration is fast.
- Confirm it fails *consistently* before treating it as a bug in the code
  under test rather than in the environment -- run it twice.
- If it only fails as part of the full suite, that is itself a finding
  (shared state, ordering dependency, a fixture leaking between tests) --
  don't paper over it by only ever running the isolated case from then on.

## 2. Isolate
Narrow *where* the failure originates before deciding *why*:
- Read the full traceback/diff, not just the last line -- the raised
  exception's location is often a symptom, not the cause.
- Bisect by commenting out or reverting suspect changes, or by adding a
  print/log at the boundary between "known good" and "known bad" and moving
  it inward, rather than reading the whole call graph up front.
- If the change is small, `git diff` against the last known-good state and
  check whether the failure disappears when it's reverted -- confirms
  causation before you've written a line of fix.

## 3. Hypothesize
State the specific mechanism, not a vague description:
- Bad: "the test is failing because of a bug in the parser."
- Good: "the parser treats a trailing comma as a new empty field; the
  fixture's last line has one, so the row count is off by one."
- A hypothesis you can't state this precisely is a sign you haven't
  finished isolating -- go back to step 2 rather than guessing a fix.

## 4. Fix
- Make the smallest change that addresses the stated mechanism -- not a
  broader refactor "while you're in there."
- Re-run the *original* reproduction from step 1 to confirm the fix, then
  the full suite (per `references/testing.md`) to confirm no regression.
- If the fix doesn't hold, that disproves the hypothesis -- return to step 3
  with what you just learned, don't stack a second fix on top of an unproven
  first one.

## When you're stuck
If two full passes through the loop haven't isolated a cause, that's a
signal to report status rather than keep guessing -- see the
`human-in-the-loop` skill for how to surface a blocker. State what you
ruled out (step 2's findings) so a human or a resumed pass doesn't repeat
the same isolation work.
