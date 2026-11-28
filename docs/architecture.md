# Architecture

strangeClaw is built around a small host process, a sandboxed agent runtime, a
host-services layer, and a strict model-driven execution loop.

## Runtime Shape

```mermaid
flowchart LR
    subgraph Sandbox["Sandbox: Yolo process or Firecracker microVM"]
        Isolation["Fire mode isolation\nno host filesystem\nno API or LLM secrets"]

        subgraph Agent["Agent loop"]
            Inspect[Inspect]
            Choose[Choose]
            Act[Act]
            Observe[Observe]

            Inspect --> Choose --> Act --> Observe --> Inspect
        end

        Skills["Skills\nworkflow context only"]
        Shell["shell\nlocal sandbox execution"]
        HTTPTools["HTTP tools\nweb_search, web_fetch, http_request"]

        Skills --> Inspect
        Act --> Shell
        Act --> HTTPTools
    end

    subgraph Host["Host-only boundary"]
        Broker["Request broker\n1. policy check\n2. credential injection\n3. response redaction"]
        Secrets["secrets.yaml\nAPI/search tokens"]
    end

    APIs["Web / external APIs"]

    HTTPTools -->|"request without credentials"| Broker
    Secrets -.->|"host-only"| Broker
    Broker -->|"validated request\nwith injected credential"| APIs
    APIs --> Broker
    Broker -->|"redacted observation"| Observe
```

The host owns adapters, session coordination, sandbox lifecycle, host-side
credentials, and host services. The sandbox owns the agent loop and enabled
tools. In Fire mode, the sandbox is a Firecracker microVM.

## Design Priorities

- Simplicity: a small Python codebase with explicit module boundaries.
- Security: the agent can run inside a Firecracker microVM; credentials stay on
  the host behind the request broker.
- Maintainability: tools are fixed runtime capabilities, skills are plain
  workflow documents.
- Expandability: adapters, skills, and host services can be added without
  changing the core loop.

## Agentic Loop

The execution loop is strict:

1. Inspect: assemble task, plan, history, tools, integrations, and activated
   skill docs.
2. Choose: ask the model for exactly one structured decision.
3. Act: execute the selected tool or model-issued control action.
4. Observe: append the result to history and emit an action event.
5. Repeat: continue until the model chooses `agent_done`, `agent_clarify`, or
   `agent_replan`.

Free-form prose is not a valid execution decision. Completion is a structured
`agent_done` action. Runtime safety exits still exist for iteration limits,
transport shutdown, and sandbox failures.

Besides the three that redirect or end the loop, the model has four more
control tools available on any turn: `agent_list_skills` and
`agent_activate_skill` to see and load a skill mid-task (see
[Skills](#skills)), `agent_read_skill_file` to page a skill's bundled
reference files, and `agent_update_plan` to update the plan's step statuses
without a full `agent_replan` (below). None of these end the loop; they refine
what the model knows or is tracking before its next `agent_done`,
`agent_clarify`, or `agent_replan`.

A context-window rejection is the one provider failure the loop treats as its
own case, because retrying the same prompt cannot succeed and recording the
failure as an observation only makes the context larger. On overflow the loop
discards the failed attempt without touching history, folds everything but the
last couple of turns into the running summary, and retries the same decision
**once, inside the same iteration** — so the recovery never costs the run a turn
it got no decision from. One recovery is allowed per task (a subagent is a
separate agent and gets its own). A second consecutive overflow, or an overflow
with nothing left to compact, ends the task with its own distinct reply rather
than looping. Every other provider failure keeps the older behaviour: it becomes
an observation the model sees, and the loop continues. That tolerance is
bounded: three consecutive provider failures (any turn the provider answers
resets the count) end the task with a failed `done` naming the provider's own
error, rather than spending every remaining iteration on a provider that is not
answering and reporting the iteration limit as the cause.

The running summary is not free-form prose: it is a sectioned Markdown
checkpoint document with a fixed schema (Goal; Constraints & Preferences;
Progress, split into Done/In Progress/Blocked; Key Decisions; Next Steps;
Critical Context). A second summarization request updates it in place —
preserving prior facts, adding what is new, and moving items between Done,
In Progress, and Blocked — rather than re-deriving it from scratch each time.
This document is also the resume contract: it round-trips through
`done.state.summary` into a follow-up task's `state.summary`, and its Next
Steps and Blocked sections are what tells a resumed run, or a human reading a
handoff, what to do next and what is still unresolved.

A follow-up task (the next task typed into the same CLI or Telegram session,
including the first one after `--resume`) does not see the earlier tasks' raw
steps as its own. Before its first planning call it folds the history it
carried in into the summary, telling the summarizer both the current goal and
the earlier one, so the summary's Goal section names the task at hand and the
earlier work moves under Progress. Its prompts then hold only its own steps,
and its `done.state.history` hands on only those, since the earlier ones are
already in the summary. A provider failure during that fold follows the usual
three-failures-in-a-row rule, and a context overflow stops the task at once;
either way the carried history and summary are handed back unchanged so the
next task can retry.

`approval_mode: review` pauses the loop exactly once, between planning and step
1 of the first execution turn, so the user can accept the plan or send it back
to be replanned. That is all it does: it gates no tool call, no file write, and
no outbound request, it runs inside the sandbox alongside the agent, and it is
not consulted again after the plan is accepted. It is a workflow affordance, not
an enforcement boundary — enforcement is host-side, in the request broker (see
[Credential Boundaries](#credential-boundaries)).

Mid-execution, the model can call `agent_update_plan` to replace the plan's
step list and mark each step `pending`, `in_progress`, or `completed` (at most
one `in_progress` at a time), so adapters render live progress instead of a
static plan. An update mutates the same plan object in place — `goal` and
`referenced_skills` are untouched — and republishes a `message role="plan"`
carrying `{goal, steps, step_status, referenced_skills}`. That message is
marked as an update so it renders without re-triggering the one-time
`review`-mode approval above.

## Execution Modes

`yolo` mode runs directly on the host. It is intended for trusted local
workflows and has no isolation.

`fire` mode runs the agent inside a Firecracker microVM. One VM runs per active
session, starts on the first task, and persists across follow-up tasks in that
session. Files and installed tooling persist within the session. Across
sessions, the guest filesystem starts fresh from a per-session rootfs copy.

## Adapters And Coordinator

Adapters own user interaction for a channel. The current adapters are CLI and
Telegram.

The coordinator owns session workers and sandbox lifecycle. A task worker drives
one task at a time, but it does not stop the session sandbox when a task
finishes. Fire sandboxes are stopped explicitly or by idle timeout.

## Tools

Tools are capabilities and form the permission boundary. They are built into the
runtime and can be enabled or disabled in config:

- `shell`: run shell commands. High risk.
- `web_search`: search via the host broker; one call may carry up to four
  independent `queries`, each its own policy-validated broker request. Low
  risk.
- `web_fetch`: fetch a public URL via the host broker. Low risk.
- `http_request`: make structured HTTP/API calls via the host broker. Medium
  risk.
- `file_read`: read a window of a text file inside the allowed roots. Low risk.
- `list_dir`: list a directory inside the allowed roots, up to three levels
  deep. Low risk.
- `file_write`: create, overwrite, or append a whole file inside the allowed
  roots. Medium risk.
- `file_edit`: replace one exact substring in a file inside the allowed roots.
  Medium risk.
- `shell_start`, `shell_poll`, `shell_write`, `shell_kill`: run a command in the
  background, read its output, feed its stdin, stop it. High risk, off by
  default, and gated by one toggle for all four (`tools.shell_sessions`).

Disabled tools are removed from the model's action surface.

The four file tools — and `shell`/`shell_start`'s `workdir` — share one
permission boundary, `agent/files.py`'s `PathPolicy`: a root allowlist that
every model-authored path is checked against before anything is opened. Absolute POSIX paths only, no `..` segments, no `~`
expansion, no unicode normalisation, and containment is decided before existence
so a path outside the roots is refused as outside rather than as "not found" —
which would otherwise answer "does this file exist?" for arbitrary host paths. A
refusal quotes only the string the model supplied.

Reads and writes are separate policy methods because they are separate threat
models. A write also requires the parent directory to resolve inside a root and
refuses a path that crosses a symlink pointing out of the roots; the tools refuse
a final component that is itself a symlink, so a write never lands on a file the
model did not name. `file_write` and `file_edit` write bytes into a temporary
file in the target's own directory and `os.replace` it over the target, so a
crash mid-write leaves the previous file intact, or no file at all for a new
path — never a half-written one. Neither tool returns content back, only byte
counts, and neither performs newline translation, so CRLF files survive a
round trip.

The mode's defaults decide the roots. Fire uses fixed guest mount points
(`/output`, `/workspace`, `/tmp/strangeclaw-work`); Yolo, which has no filesystem
isolation, derives a narrow pair from the caller's working directory and the
session outputs directory, and refuses to default to `$HOME`. `Tools` reads
`mode: yolo` from the config it is handed to tell the two apart: the Fire guest
config is the sanitized MMDS payload and carries no `mode` key, so anything that
is not explicitly Yolo gets the conservative Fire defaults. A root allowlist that
cannot be built removes all four tools from the action surface rather than
falling back to a wider or narrower one, and `workdir` is refused for as long as
that lasts rather than running unchecked.

The `shell` tool builds its child environment from an explicit allowlist
(`PATH`, `HOME`, `LANG`, `TERM`, `TZ`, plus `shell.env_passthrough`) instead of
inheriting the agent process environment, so that property does not depend on
which sandbox the tool happens to run in. In Fire mode the guest environment is
already built from scratch by guest init, so this changes nothing there. A call
may add its own variables with `env` and choose its own working directory with
`workdir`; the added names are filtered by the `shell.env_denylist` globs, so the
allowlist governs what is inherited and the denylist governs what the model may
add. `workdir` is a model-authored path like any other, so it goes through the
same file path policy the file tools use: an absolute directory inside the
allowed roots, with no
`~` expansion and no `..`, and it is refused outright when the roots could not
be built.

`shell` output is capped at `shell.max_output_chars` (per call, overridable up to
a hard ceiling), keeping the head *and* the tail of each stream — errors live at
the end. When a stream is cut, the truncated text carries a notice saying what
was omitted and naming a retrieval command, and the full stream is written to
`<output_dir>/.logs/<task>-<n>.{out,err}` inside the sandbox, referenced by
`full_stdout_path`/`full_stderr_path` on the observation. Those spill files are
scratch: cleared at task start and on stop, and excluded from the `done.files`
export so a multi-megabyte log never leaves the sandbox as a deliverable.

`web_fetch` is intentionally a pass-through tool *on the host side*: the broker
returns `status_code`, `headers`, decoded UTF-8 `body`, and `truncated`, and the
host does not parse or summarize fetched content.

Everything above that happens in the guest. The tool's `extract`
(`text`/`markdown`/`raw`), `offset`, `max_chars`, and `find` arguments select
what of a fetched page enters the observation: extraction runs in the sandbox
with the stdlib-only `agent/textextract.py` (`html.parser`, no new rootfs
dependency), and the guest keeps a three-entry LRU cache of fetched pages so
paging or searching one document costs a single broker call. The cache lives in
guest memory, is bounded by `web_fetch.max_response_bytes` per entry, and is
cleared by `Tools.reset_task_state()` along with the shell spills. `extract: raw`
with no reading arguments returns the broker's envelope unchanged.

### Background sessions

`shell` is one-shot: `timeout_seconds` kills whatever outlives it and the loop
blocks until it does, so a dev server, a full test run or a program that prompts
has no home there. `shell_start` / `shell_poll` / `shell_write` / `shell_kill`
give those commands one, layered on `agent/shell_sessions.py`'s `SessionManager`:
a detached child per session in its own process group, a daemon reader thread
draining it into a bounded ring, and one watchdog enforcing
`shell.session_max_seconds`. Waiting becomes voluntary and bounded — a poll may
block up to 30 seconds and returns the moment output arrives or the child exits.

Output is paged rather than truncated: a poll returns at most
`shell.max_output_chars` (or its own `max_chars`) and the remainder stays
buffered, with `has_more` saying so, while the ring's own overflow is reported as
`dropped_bytes` rather than hidden. `shell_poll` without a `session_id` lists the
sessions, so a lost id is recoverable without a new process.

The manager belongs to the `Tools` instance, which makes the ownership boundaries
fall out for free: a subagent builds its own `Tools`, so it gets its own manager
and cannot see, read or kill a parent's session. `Tools.reset_task_state()` kills
every session and forgets the table, so the agent's existing calls at task start
and on stop mean no child, id or buffer survives a task.

## Skills

Skills are workflow context, not executable permissions. A skill is a directory
under `skills/` with `SKILL.md` frontmatter and optional `references/`,
`scripts/`, and `assets/` files.

Installing a skill grants no new access. Skills can only influence how the model
uses already-enabled tools. Bundled files are loaded on demand through
`agent_read_skill_file`; bundled scripts are only inert files until the model
uses the `shell` tool to run them.

Bundled skills fall into two layers. Supervision skills encode a supervisor's
judgment and are domain-agnostic: `verify-work` (derive acceptance criteria,
check a returned artifact against them, decide accept, redo or escalate),
`human-in-the-loop` (cadence and content of status updates, when to ask via
`agent_clarify` versus proceed on a stated assumption, briefing a subagent that
cannot itself ask), and `checkpoint-and-resume` (make progress durable across
an ephemeral VM or context reset). Domain skills supply the mechanics a
supervision skill is generic about; `code-project` is the first one, covering
toolchain detection, running tests, and the reproduce-isolate-hypothesize-fix
debugging loop. The two layers compose: `code-project` activates `verify-work`
before it reports a fix done, rather than duplicating verification logic
itself. A later domain (research, data work, ops) would plug into the same
supervision skills unchanged.

Activation happens at two points, not one. At planning time the model names
skills in `plan.referenced_skills` and the loop injects each SKILL.md before the
first execution turn. Mid-execution, the model can call `agent_list_skills` to
see the whole index again and `agent_activate_skill` to add one for the rest of
the task — the case where the need for a skill only becomes apparent after a few
observations, which previously cost a full `agent_replan`. A mid-task activation
writes into the same activated-skills mapping the loop already passes to the
model, and is merged back into `plan.referenced_skills`, so a later
`agent_replan` — which asks the model for a brand-new plan — cannot silently
drop it. `skills.max_activated` (default 6) bounds the two paths together;
activating past the cap is an error observation, not a growing context.

Discovery is warn-don't-fail: a skill whose `SKILL.md` is missing required
frontmatter, is unparseable, is unreadable, or duplicates a name already loaded
is skipped, and startup continues. Each skip records a coded diagnostic
(`missing_name`, `missing_description`, `invalid_frontmatter`, `unreadable`,
`duplicate_name`, plus the load-anyway `name_mismatch` warning) with the
directory it came from. `Skills.summary_line()` renders those as one line —
`4 skills loaded, 1 skipped: notion (missing_description).` — which the planning
prompt carries, `agent_list_skills` returns, and the agent logs, so a broken
skill is not indistinguishable from an absent one.

## Subagents

Subagents let the parent agent delegate a separable subtask to a child agent.
They are opt-in and disabled by default.

### What they are for

In this release subagents are about **context economy and focus, not speed**.
Because a child runs sequentially in the parent's thread, delegation is, if
anything, slightly *slower* (the child does its own planning). The value comes
from elsewhere:

- Context-window economy: a child does its noisy work (many tool calls, large
  tool outputs) in its own fresh context and returns only a compact result, so
  the parent's history grows by one bounded observation instead of dozens of raw
  outputs. This lets one agent take on larger tasks without its own context
  collapsing into summaries.
- Focus: a child gets a narrow goal, a tool subset, and specific skills, with no
  distraction from the parent's broader history.
- Least-privilege per subtask: a child can be handed exactly the tools a subtask
  needs (for example, research with `web_fetch` but no `shell`), shrinking the
  blast radius of that unit of work.
- Disposable failure context: a child's dead ends stay in the child; the parent
  sees one bounded result and can retry narrower or move on.

It is not a speedup, and for tasks that are not context-heavy or separable it is
pure overhead — which is why it is disabled by default. Parallel subagents (the
actual speedup) are a future direction; the sequential design here is the safe
foundation for them.

### How they work

- Capability, not a skill: `spawn_subagent` is an agent-dispatched capability
  gated by two switches that must both be true — `tools.spawn_subagent` (the
  model sees it) and `subagents.enabled` (the runtime runs it).
- Sequential and blocking: one child runs at a time. The child runs
  synchronously in the parent's thread, so the parent is suspended until the
  child finishes and then observes one structured result. Parallelism is not
  implemented yet.
- Same sandbox and session: the child runs in the same Yolo process or Fire VM
  as the parent and shares its filesystem, so it can read files an earlier task
  or the parent created in the same session.
- Subset-only permissions: a child may use only a subset of the parent's enabled
  tools, can never gain a tool, integration, or credential the parent lacks, and
  cannot spawn its own children (no recursion in this release).
- Inherited settings, never widened: a child inherits the parent's
  `approval_mode` and can never be more permissive than its parent. The mode is
  taken from the parent's own task, not from the `spawn_subagent` arguments, so
  the model cannot pick a laxer mode for a child than it is running under
  itself.
- Non-interactive: a child cannot ask the user anything. If it lacks
  information it finishes and reports the gap in its reply; the parent decides
  what to do next. A child that inherits `review` publishes its plan into its
  own private event stream and proceeds; it never waits for a reply that, by
  construction, nobody can send.
- Isolated output: each child writes to `/output/subagents/<child_id>/`. The
  parent receives the child's report and file metadata as a single observation,
  and the child's internal events never reach adapters.
- Shared credential boundary: the child uses the same host-side broker and, in
  Fire mode, the same LLM proxy as the parent. No new credentials or host
  permissions are introduced.

Use subagents for separable investigation or implementation subtasks where a
child can work in its own context and return a compact result. Keep each child's
task and context explicit and minimal. Configuration fields are documented in
[Configuration](configuration.md#subagents).

## Host Services

Host services are request/response handlers reachable from the sandbox through
the existing event stream:

- `broker`: validates and executes HTTP/search/API tool calls.
- `llm`: handles Fire-mode model calls from the guest.

In Yolo mode, host-service calls are in-process. In Fire mode, they are
multiplexed over the same vsock JSONL stream as agent events.

## Transport Framing

Events are newline-delimited JSON. Both readers — `VsockTransport.receive` in
the guest and `FireSandbox._receive_raw_event` on the host — buffer partial
reads in instance state that survives a receive timeout, so the buffer is
bounded by `host_services.max_frame_bytes` (4 MiB by default) as bytes arrive,
before anything is parsed. Exceeding the cap with no delimiter, or reaching EOF
with a partial frame still buffered, is a fatal framing error: the reader clears
its buffer, closes the connection, and raises an error naming the condition and
the number of truncated bytes. A stream that has failed this way is never
resumed.

This matters most in the host direction, where the buffered bytes are guest-
controlled and cross the microVM trust boundary.

## Credential Boundaries

External API/search credentials live in `~/.strangeclaw/secrets.yaml` and are
held by the host-side request broker. The model requests an integration by name;
the broker validates policy, injects credentials, executes the request, redacts
responses, and returns an observation.

In Fire mode, LLM provider credentials stay in the host process. The guest uses
`LLMProxyRuntime` to call the host-side `llm` service and does not receive
LiteLLM provider configuration or API keys.

## Sessions

Each session stores state under `~/.strangeclaw/sessions/<id>/`:

- `state.json`: redacted task state.
- `outputs/`: files exported from the sandbox.
- `events.jsonl`: optional redacted event journal.

Fire mode does not support `--resume` across sessions because guest filesystems
are ephemeral across sessions. Within a running Fire session, files persist
until the VM is stopped.
