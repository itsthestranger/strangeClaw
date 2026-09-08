# Changelog

Pre-1.0 semantic versioning: minor versions may add features.

## [Unreleased]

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

### Changed
- `agent_read_skill_file` pages skill reference files instead of hard-truncating
  them: optional `offset` and `max_chars` select the window, and the observation
  reports `offset`, `chars_returned`, `total_chars` and `has_more`.

### Fixed
- A clean `/exit` on an idle Fire session no longer prints
  `=== STRANGECLAW GUEST FATAL ===` to the guest console. The sandbox sends the
  guest a `stop` event and waits briefly for it to exit before closing the
  vsock, and the guest treats a transport closed while idle as a clean exit.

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
