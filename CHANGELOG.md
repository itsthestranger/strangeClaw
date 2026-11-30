# Changelog

Pre-1.0 semantic versioning: minor versions may add features.

## [0.4.1] - 2026-11-30

### Fixed
- Broker path checks now see the path as it is sent. A named integration's
  `allowed_paths` could be escaped with dot segments:
  `GET https://api.github.com/repos/../orgs/acme/members` matched `/repos/*`
  and was sent as `/orgs/acme/members` with the GitHub token, and the same held
  for `%2e%2e` and for redirect hops. Policy-validated requests must now match
  `allowed_paths` both as written and as `requests` will send them, and a path
  with a dot segment (`.` or `..`, literal or percent-encoded), an encoded slash
  or backslash (`%2F`, `%5C`) or a literal backslash is refused on the initial
  request and every redirect hop. `web_fetch`, which carries no credential, is
  unchanged. Security fix; affects 0.4.0 and earlier.
- Broker host, port and userinfo checks now see the URL as it is sent. The
  broker read a URL's scheme, host and port with `urlparse`, but `requests`
  parses the authority differently: `https://evil.example\@api.github.com/...`
  passed `allowed_hosts: ["api.github.com"]` and was sent to `evil.example`
  with the credential, `https://api.github.com:8443/` carried the credential to
  any port, `user:password@` in a URL made `requests` replace the injected
  `Authorization` with a Basic header of the model's choosing, and
  `allowed_hosts` and the SSRF check compared an internationalised host in
  Unicode while `requests` sent its `xn--` form. The scheme, host and port are
  now read from the URL `requests` prepares, a URL that Python's parser reads
  differently is refused, and userinfo is refused for named integrations,
  public `http_request` and `web_fetch`, on the initial request and every
  redirect hop. Hosts compare lower-cased in IDNA form, the pinned connection on
  the public paths refuses any other scheme, host or port, a URL `requests`
  would pass through unprepared is refused, and denials echo the URL with its
  userinfo redacted, or a placeholder when the URL cannot be read as sent. An
  unusable `denied_hosts` entry is dropped with a warning and the rest of the
  list kept. Security fix; affects 0.4.0 and earlier.

### Changed
- **Upgrade note:** a bare `allowed_hosts` entry now allows only the scheme's
  default port (443 for https, 80 for http). Name another port with
  `host:port`, or allow any with `host:*` (IPv6: `[::1]:8080`, `[::1]:*`). An
  integration that talks to a service on another port stops working until its
  entry names the port: a local SearXNG at `http://localhost:8080/search` needs
  `allowed_hosts: ["localhost:8080"]` under `credentials._web_search`, and the
  host logs a warning at startup naming the entry to add whenever
  `web_search.endpoint` lies outside that policy. A malformed entry skips its
  integration with a warning naming it. Public requests and `web_fetch` still
  reach any port. The minimum `requests` is now 2.32.0, and `idna` is a
  declared dependency.

## [0.4.0] - 2026-11-29

### Added
- `agent/files.py`, the path policy every file-naming tool goes through:
  absolute POSIX paths only, no `~` expansion, `..` refused rather than
  collapsed, containment against a root allowlist of at most 16 roots, and a
  write-side symlink walk that refuses a component pointing out of the roots.
  Refusals are returned values that never quote a resolved host path. Fire
  roots default to `/output`, `/workspace` and `/tmp/strangeclaw-work`; Yolo
  roots default to `<cwd>/workspace` plus the session outputs directory, never
  the home directory.
- `agent/shell_sessions.py`, a background process manager: long-running
  commands run as detached process groups the agent can start, poll for new
  output, write to, list and kill. Output sits in a bounded ring that reports
  dropped bytes, pty mode is available, and a watchdog kills a session that
  outlives its wall-clock limit. The tools that expose it come with K2.6.
- `web_fetch` read observations carry `from_cache`, true when the page was
  served from the guest-side cache and no broker call was made, so paging cost
  is visible in a session journal.
- `agent_clarify` can offer two to six tappable options (`label` up to 60
  chars, optional `description` up to 200) with an `allow_free_text` flag,
  default true. The `clarification` message carries a structured `content`
  object when options are given and the plain question string otherwise.
- `skill-creator` skill: `scripts/init_skill.py` scaffolds a minimal valid
  skill directory and `scripts/quick_validate.py` checks frontmatter,
  description length, leftover placeholders and bundled-file references.
- `checkpoint-and-resume` skill: `scripts/patch_out.sh` commits work in
  progress onto a timestamped checkpoint branch, leaves the original branch
  clean, and exports a patch series into `/output/checkpoints/`. The loop
  checkpoint ties the summary's Next Steps and Blocked sections to when a
  resumable `agent_done` should fire. The credentialed push half is out of
  scope until a host-side version-control service exists.
- `file_read` and `list_dir` capability tools, default on, low risk. `file_read`
  pages a text file by character offset and reports a binary file as
  `{binary, size_bytes}` instead of content; `list_dir` returns sorted typed
  entries up to three levels deep, capped with `truncated`, and reports symlinks
  without following them.
- `file_write` and `file_edit` capability tools, default on, medium risk.
  `file_write` creates, overwrites or appends a whole file; `file_edit` is
  `str_replace` with exact-once semantics (zero and two-or-more matches are both
  errors) and reports the 1-based line it changed. Both write through a temporary
  file in the target's own directory plus `os.replace`, so no half-written file
  can survive a crash; both refuse to write through an existing symlink, return
  byte counts rather than content, and leave line endings untouched. All four
  file tools share the `agent/files.py` root allowlist; a root allowlist that
  cannot be built removes them from the action surface rather than widening or
  narrowing it.
- `agent_list_skills` and `agent_activate_skill` control tools: the model can
  re-read the skill index mid-task and activate a skill it only realised it
  needed after a few observations, instead of paying for a full `agent_replan`.
  An activation lasts the rest of the task, unlocks that skill's bundled files
  for `agent_read_skill_file`, and is merged back into `plan.referenced_skills`
  so a later replan cannot drop it. `skills.max_activated` (default 6) bounds
  mid-task activation; past the cap, and for an unknown name, the model gets an
  error observation.
- Skill discovery records coded diagnostics instead of only logging:
  `missing_name`, `missing_description`, `invalid_frontmatter`, `unreadable`,
  `duplicate_name`, and the load-anyway `name_mismatch` warning, each with the
  directory it came from. `Skills.diagnostics()` exposes them and
  `Skills.summary_line()` renders one line ("4 skills loaded, 1 skipped: notion
  (missing_description).") that the planning prompt, the `agent_list_skills`
  observation and the agent log all carry, so a broken SKILL.md is no longer
  indistinguishable from an absent one. Startup still never fails on a broken
  skill.
- The CLI renders structured clarifications with numbered options and a
  free-text hint; a numeric reply submits the option's label, and empty,
  out-of-range or disallowed input re-prompts.
- Telegram renders clarification options as an inline keyboard: one button per
  option (labels on the buttons, descriptions in the message body), callback
  data `sc:<session-key>:<token>:<index>` well under Telegram's 64-byte cap, and
  a per-chat pending map that resolves the index back to the label host-side.
  Stale or unauthorized taps are answered and submit nothing; free text is still
  accepted unless `allow_free_text` is false. The keyboard helper is generic, so
  approve/deny prompts can reuse it.
- `code-project` skill: detects a project's language, build system and test
  runner from the files present rather than assuming one, scaffolds a fresh
  Python project, runs its tests with a concise failure summary, and routes to
  references for the debugging loop and sandbox-safe dependency management. It
  is the first bundled skill exercising stage-3 disclosure with `scripts/`,
  `references/` and `assets/` end to end.
- `files:` config section: `allowed_roots` (at most 16 absolute POSIX roots) and
  the `max_read_chars`, `max_write_bytes`, `max_list_entries` caps, validated at
  config load and fatal when wrong. Yolo expands `~` and cwd-relative roots on
  the host, so no runtime and no guest ever sees a tilde; Fire refuses both
  spellings because its roots are guest paths, and the validated section now
  crosses to the guest via MMDS as strings and ints.
- `shell_start`, `shell_poll`, `shell_write` and `shell_kill`: run a command in
  the background, read its output as it arrives (paged, never dropped in the
  middle), feed its stdin, and stop it, for dev servers, long test runs and
  programs that prompt. All four sit behind one config toggle,
  `tools.shell_sessions` (default off), bounded by `shell.max_sessions`,
  `shell.session_buffer_bytes` and `shell.session_max_seconds`, which reach a
  Fire guest too. Sessions are per-agent and per-task: a subagent never sees its
  parent's sessions, and every session is killed and forgotten when a task ends,
  including at the end of a single-task Yolo run.
- `agent_update_plan {steps: [{step, status}], explanation?}` lets the model
  replace the plan's step list and mark each step `pending`, `in_progress` or
  `completed` (at most one `in_progress`). It mutates the plan in place, so
  `goal` and `referenced_skills` are untouched, and republishes the plan message
  marked as an update so adapters and the coordinator render it without
  re-triggering `review`-mode approval. CLI and Telegram show `[x]`, `[>]` and
  `[ ]` markers per step; a plan without statuses renders as before.
- A status message surfaces the skill discovery summary to the operator at task
  start whenever a skill failed to load, so a broken `SKILL.md` is visible
  without reading logs.
- `web_search` takes up to four `queries` in one call alongside `domains`
  (at most 10 hostnames), `recency_days` (1 to 3650) and a per-query
  `max_results`. One decision, one observation, N broker calls: independent
  searches cost one turn instead of four. The answer is
  `{groups: [{query, results}], partial}`, `partial` true when a rate limit
  stopped the run so only the missing queries need re-running; a plain `query`
  call still returns the flat `results` list, byte for byte as before. Filters
  map to Brave `freshness` / SearXNG `time_range` and a `site:` clause, and
  every query is its own policy-validated, rate-limited broker request: the
  broker re-checks query count and length, the domain pattern and the recency
  range itself, and refuses any query containing CR or LF. A `rate_limit` set
  on `_web_search` in `secrets.yaml` is now honoured; previously the search
  handler never consumed it.
- `verify-work` skill (supervision): derive acceptance criteria from the goal
  or `expected_output`, distinguish "looks done" from "is correct", treat
  worker and subagent output as external data, and end every verification
  with a `## Evidence` section before deciding accept, redo or escalate.
  `code-project` now activates it before reporting a fix done.
- `human-in-the-loop` skill (supervision): cadence and content of status
  updates, when to ask via `agent_clarify` with options versus proceeding on a
  stated assumption, batching questions into one call, surfacing blockers
  early, and briefing subagents, which cannot clarify, with assumptions
  decided up front.

### Changed
- `github` skill split into a short router `SKILL.md` plus five task-scoped
  references (pull requests and reviews, contents writes, Actions, search,
  git-data), keeping activation cheap while covering the GraphQL-only gaps
  (draft toggle, auto-merge) and the `position`/`line`/`side` review-comment
  trap. The example `github` integration policy now allows `/search/*`,
  `/repos/*/actions/*` and `/user/*`, with `PUT`/`DELETE` documented as opt-in
  (commented out) for write workflows.
- `agent_read_skill_file` pages skill reference files instead of hard-truncating
  them: optional `offset` and `max_chars` select the window, and the observation
  reports `offset`, `chars_returned`, `total_chars` and `has_more`.
- Native tool calling defaults to `native_tool_choice: auto` and sends the
  configured mode as is. Every mode except `forced_function` used to be sent as
  `required`, so even `auto` forced a tool call; on Anthropic's Haiku 5.5 that
  made the model skip thinking and repeat the same call until the iteration
  limit, and Anthropic's Opus 5.5, Sonnet 5.5 and Fable reject a forced call
  outright. A reply without a tool call is still rejected, never parsed as prose.
- The default `context.token_budget` is 16000, up from 4000, which the
  execution prompt's fixed part alone used to nearly fill. A configured value
  still wins.
- The budget now covers only the prompt strangeClaw assembles; the tool
  definitions travel with each provider call and are not counted against it.
- After a follow-up task, `done.state.history` holds only that task's own
  steps, since the earlier ones are folded into its summary, and every
  summarization request carries the current goal.

### Fixed
- Shell `env` keys are matched with `fullmatch`, so a key with a trailing
  newline no longer passes name validation and slips past a denylist entry
  anchored at its end.
- The broker clamps `web_search.max_results` to the configured cap for both
  the `query` and `queries` payloads instead of honouring whatever the guest
  sent.
- `shell` and `shell_start` resolve their `workdir` argument through the same
  path policy as the file tools instead of accepting any existing directory and
  expanding `~`. It must now be an absolute path inside the allowed roots, with
  no `..`, and it is refused outright when the root allowlist could not be
  built rather than running unchecked. Omitting `workdir` is unchanged.
- The Yolo agent's output directory was the literal `/output`, a path that
  exists only in the Fire guest. It is now the per-session
  `~/.strangeclaw/sessions/<id>/outputs`, created on demand and always an
  allowed file-tool root.
- The skill-creator's `references/strangeclaw-skill-format.md` matched the
  `strangeclaw*.md` ignore pattern meant for the planning documents and was never
  committed, so a fresh clone shipped a skill referencing a missing file. The
  pattern is anchored to the repository root and the file is tracked.
- Spill files under `<output_dir>/.logs/` are now removed at the end of a
  single-task run, matching what the persistent loop already did on `stop`.
- A clean `/exit` on an idle Fire session no longer prints
  `=== STRANGECLAW GUEST FATAL ===` to the guest console. The sandbox sends the
  guest a `stop` event and waits briefly for it to exit before closing the
  vsock, and the guest treats a transport closed while idle as a clean exit.
- `patch_out.sh` no longer fails with "ambiguous argument 'HEAD'" on a freshly
  scaffolded repository that has no commits yet. The work in progress is
  committed onto the checkpoint branch as the repository's first commit and
  exported with `format-patch --root`, and the caller's original, still unborn,
  branch is restored with an empty index and tree, since `git checkout` cannot
  check out a branch that has no commit.
- The Fire guest image and entrypoint only created `/output`, though the
  default file roots and the docs promised `/workspace` and
  `/tmp/strangeclaw-work` as well, so the first `file_write` or `workdir`
  naming either path failed on a missing directory. The entrypoint now creates
  all three roots at boot and the image ships `/workspace` alongside `/output`.
- A provider failure during execution was retried without limit: each
  runtime error became an `agent_decision_error` observation and cost one
  iteration, so a daily-quota 429 arriving mid-run recorded twenty-odd
  identical errors in two seconds and the task was finally reported as having
  reached the iteration limit, hiding the quota error that stopped it. Three
  consecutive provider failures now end the task with a failed `done` naming
  the provider's own message, the third failure still journalled. Any turn the
  provider answers resets the count, including one whose decision the loop
  cannot parse, and a context overflow keeps its own compaction-and-retry path.
- The native tool-calling probe no longer reads a slow or rate-limited
  endpoint as one without tool calling. It runs under the configured
  `timeout_seconds` with a token budget a reasoning model can finish inside,
  and a timeout, a 429, a 5xx or a connection failure is surfaced as a request
  error and probed again on the next turn instead of pinning the session to
  schema-in-prompt for good. The resolved mode is logged at INFO and every
  fallback at WARNING with its reason, so an operator can see a session
  configured for native tool calls stop using them.
- The iteration-cap message named only the guard that stopped the run. The
  loop now reads the tail of its own history and appends the cause to both the
  clarification and the failed `done` reply: three identical calls to one tool,
  or three turns that produced no valid decision with the last error quoted on
  one line. A tail showing neither pattern keeps the message it always had, and
  the subagent runner matches the reply as a prefix, so a capped child still
  reports `max_iterations`.
- The native tool-calling probe sends the configured `llm.temperature`
  instead of a hardcoded 0.0. A provider that accepts only one temperature,
  such as Anthropic's `claude-haiku-5-5`, which rejects anything but 1,
  answered the probe with a 400 that was read as "no native tool calling", so
  the session fell back to schema-in-prompt although every real request was
  valid. The probe now matches the session's real requests.
- A provider failure during planning was retried until the iteration limit:
  the consecutive-failure stop covered only the execution loop, so a run whose
  configured model did not exist printed the same `agent_decision_error` for
  every planning attempt until the operator interrupted it, and a replan that
  kept failing mid-task ended as an "Internal error". Planning now follows the
  same rule as execution: three consecutive provider failures end the task with
  a failed `done` naming the provider's own message, the third failure still
  journalled. A returned plan resets the count, and a context overflow keeps
  its own compaction-and-retry path.
- When `~/.strangeclaw/config.yaml` is missing, the fallback to the
  repository's example config is now announced with a warning naming the path
  searched, the `HOME` in effect and the example file used. Some sudo
  configurations reset `HOME` to `/root` even with `--preserve-env=HOME`, which
  made a Fire session run silently on the example's model and settings with its
  state under `/root`; the setup guide now passes `HOME` through `env` instead.
  LiteLLM's "Provider List" and "Give Feedback / Get Help" banner is switched
  off so it no longer buries the provider error.
- Native requests ask the provider for at most one tool call per turn
  (`parallel_tool_calls: false`) where LiteLLM reports the provider supports
  it; elsewhere a reply with several calls is still rejected with the count.
  The tool-calling probe asks for its call by name, so a model in `auto` mode
  is no longer mistaken for one without tool calling, and a forced mode the
  endpoint rejects steps down to `auto` before schema-in-prompt, each step
  logged as a warning.
- Trimming an execution prompt to the token budget no longer drops the newest
  history entry. The oldest raw entries go first, then the summary, and a
  prompt still over budget is sent and left to the provider's overflow
  handling. Before, a summary that did not fit took every history entry with
  it, so the model never saw the result of its own last step and repeated it.
  Any trimming logs a warning, and the prompt carries `elided_history_entries`
  so the model knows earlier steps are missing.
- The execution prompt no longer repeats every tool's full definition in its
  user payload. The provider already receives them with each call, so they
  were billed twice and used most of the budget before any history; with 16
  tools the prompt without history drops from about 3,500 tokens to about 400.
- A follow-up task in a CLI or Telegram session, including the first after
  `--resume`, no longer treats the earlier tasks' raw steps as its own or keeps
  their goals as its Goal. Before its first planning call it folds the carried
  history into the summary, naming the current and the earlier goal, so its
  prompts hold only its own steps. A provider failure during that fold stops
  the task on the usual three-in-a-row rule, an overflow stops it at once, and
  the carried state is handed back unchanged for the next task to retry.
- Skills the planner lists in `referenced_skills` now count toward
  `skills.max_activated`, the limit `agent_activate_skill` already enforced, and
  the planning prompt states it. Skills activated during the task keep their
  places so a replan cannot drop them, the plan's own fill the rest in order,
  and each one left out is refused with the same message as a refused
  `agent_activate_skill`, so the model sees it and the journal records it. The
  plan shown to the model and kept in the task state lists only active skills.
  Before, a plan could activate any number of skills.
- The Fire guest mounts `/proc` and `/dev/pts` at boot. Nothing in its boot
  chain did, so `ps` and `pgrep` failed with "/proc must be mounted", the agent
  logged `rss=n/a` on every iteration, and a `shell_start` session with
  `tty: true` could not get a pseudo-terminal. Each mount is skipped when the
  filesystem is already in place, and a failed mount stops the boot.
- The Fire guest links `/dev/fd` and `/dev/std{in,out,err}` into `/proc/self/fd`
  and mounts a tmpfs at `/dev/shm` at boot. Its `/dev` is a bare devtmpfs with
  none of these, so bash process substitution (`cat <(cmd)`) failed with "No
  such file or directory" and Python's `multiprocessing.Lock()` raised
  FileNotFoundError. The tmpfs is capped at 25% of guest RAM, anything already
  at a link path or an existing `/dev/shm` mount is left alone, and a failure
  stops the boot.
- The Fire guest image installs pytest into the agent venv instead of apt's
  `python3-pytest`. The apt package ships only `pytest-3`, for the system
  Python 3.10, while the model's `PATH` puts the agent venv (Python 3.11)
  first, so `code-project`'s `run_tests.sh` found neither `pytest` nor
  `python3 -m pytest` and exited 2 with "no test runner detected".
- The host prints the native tool-calling probe's resolved mode
  (`native tool-calling probe: mode=auto`) when the probe finishes. The host
  never configured logging, so that INFO line was invisible and only fallback
  warnings showed. The probe now logs on its own `agent.llm.probe` logger,
  which the host and `scripts/test-llm-client.py` show on stderr at INFO;
  every other INFO record stays hidden.

## [0.3.0] - 2026-09-07

### Added
- Hermetic, keyless test runner: `test.sh` builds a temporary `~/.strangeclaw`
  and refuses to run against the real one, so no test can read host secrets.
- Provider-level LLM fake (`tests/fake_provider.py`): a loopback
  OpenAI-compatible server a real `LLMClient` talks to, plus a `tests/regressions/`
  layout with one file per defended behaviour.
- Context-overflow recovery: a provider context-window rejection now forces one
  compaction and exactly one retry inside the same iteration; a second overflow
  ends the task instead of looping.
- The history summary is a sectioned checkpoint (goal, constraints, progress,
  decisions, next steps, critical context) with a preserve/add/update contract,
  and is the resume contract a follow-up task reads.
- `shell` gained `workdir`, `env`, and a per-call `max_output_chars`. Output is
  head+tail truncated with a retrieval notice, and the full stream spills to
  `<output_dir>/.logs/` for the model to `grep` in a later call.
- `shell.max_output_chars` and `shell.env_denylist` config keys; the denylist
  filters model-supplied `env` names against operator globs.
- `runtime.timezone` config key and a `now` block (ISO timestamp, zone,
  weekday) in every planning and execution prompt.
- `agent/textextract.py`: stdlib-only HTML to text/markdown extraction, run in
  the guest so the host still parses nothing.
- `web_fetch` reading arguments `extract`, `offset`, `max_chars` and `find`,
  with a three-entry guest-side page cache, so paging one document costs one
  broker call. New `web_fetch.max_output_chars` ceiling.
- `broker.public_policy.denied_hosts`: case-insensitive globs refused before
  DNS resolution, defaulting to the metadata and split-horizon names.
- `host_services.max_frame_bytes`, enforced identically by the host reader and
  the guest transport and published to the guest through MMDS.
- Guard tests for the rootfs `COPY` manifest and for `config.example.yaml` keys
  being documented in `docs/configuration.md`; `docs/security-notes/K1.md`.

### Changed
- Subagents inherit the parent's `approval_mode` instead of a hardcoded `auto`,
  and a child can never be more permissive than its parent.
- `approval_mode` is documented as a plan-review affordance, not a security
  control: it gates no tool call and no external effect.
- SSRF-checked requests connect to the address that was validated, pinned per
  redirect hop, with the original hostname kept for `Host`, SNI and certificate
  verification. Pinning failures deny rather than fall back.
- The `shell` tool builds its child environment from an explicit allowlist
  (`PATH`, `HOME`, `LANG`, `TERM`, `TZ` plus `shell.env_passthrough`) instead of
  inheriting the agent process environment.
- Capability-tool schema descriptions state the return envelope, truncation and
  retrieval behaviour, when not to use the tool, and the broker denial contract;
  every parameter carries a description.
- Event validation rejects unknown top-level keys per event type, replacing the
  hand-written special case for a smuggled `llm` key on `task` events.
- `context.max_output_chars` is deprecated: it warns and maps onto
  `shell.max_output_chars` for one release.

### Fixed
- A failure event no longer overwrites a session's accumulated `state.json`
  with an empty object.
- A rejected multi-tool-call decision now tells the model why, in Fire mode as
  well as Yolo — the reason is carried across the host-side LLM proxy.
- Unbounded frame buffering on both ends of the vsock transport: a peer that
  never sends a newline is dropped instead of growing the buffer.
- `Coordinator.start_task` can express a failed start rather than always
  returning `"started"`.
- Configs that set only `llm_max_request_bytes` load again: `max_frame_bytes`
  is derived from it instead of being rejected by the cross-field rule.

## [0.2.0] - 2026-06-26

### Added
- Sequential in-VM subagents: the agent can delegate a subtask to a child agent
  in the same sandbox that returns one bounded result. Disabled by default;
  gated by both `tools.spawn_subagent` and `subagents.enabled`.
- `SubagentRunner` runs children synchronously in the parent's thread, with
  per-call iteration/timeout caps and a per-task fan-out cap.
- Child output is isolated under `subagents/<child_id>/` with traversal/symlink
  rejection and a size cap; subagent journaling supports `none`/`summary`/`full`.
- Children are non-interactive and may use only a subset of the parent's tools;
  `spawn_subagent` recursion is disabled.

## [0.1.0] - 2026

Initial release: Yolo and Fire modes, request broker, host-side LLM proxy, CLI
and Telegram adapters, and the Agent Skills format.
