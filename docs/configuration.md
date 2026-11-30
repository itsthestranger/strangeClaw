# Configuration

strangeClaw loads config from `~/.strangeclaw/config.yaml`, falling back to
`config.example.yaml` when local config is absent.

## Top-Level Keys

- `mode`: `yolo` or `fire`; see [Architecture](architecture.md#execution-modes).
- `adapters.enabled`: which user-facing channels run, e.g. `[cli]`.
- `approval_mode`: `auto` or `review`. `review` pauses once, after planning, for
  the user to accept the plan or send it back to be replanned. It is a workflow
  affordance only — it gates no tool call and no external effect, and it runs
  inside the sandbox. Enforcement lives host-side in the request broker.

## Time Zone

```yaml
runtime:
  timezone: Europe/Vienna
```

`runtime.timezone` is an IANA zone name. Every planning and execution prompt
carries a small `now` block built from it:

```json
{"iso": "2026-09-07T14:22:41+02:00", "timezone": "Europe/Vienna", "weekday": "Monday"}
```

Without it the model has no date at all and falls back to its training cutoff,
so "this week" and any recency filter are unanswerable.

The whole `runtime` section is optional. When it is absent, the default is the
host's local zone name if it can be resolved — a `TZ` naming a zone the host's
tz database knows, else the zone name in the `/etc/localtime` symlink target —
and `UTC` otherwise. A name the host's tz database does not know is rejected at
config load, naming the key; so is a non-string value, and a `runtime` that is
not a mapping.

In Fire mode `runtime.timezone` is the **only** `runtime` key forwarded to the
guest: the MMDS sanitizer drops everything else under `runtime` and substitutes
`UTC` for a missing, non-string, or unknown value. The `now` block itself is
built in the guest, from the guest clock, at the moment each prompt is
assembled. A guest that receives no `runtime` key at all uses `UTC` rather than
failing.

## LLMs

Configure the model under `llm`:

```yaml
llm:
  model: anthropic/claude-sonnet-4-20250514
  api_key: ${ANTHROPIC_API_KEY}
  api_base: null
  max_tokens: 4096
  temperature: 0.2
```

Local models work by setting `api_base` for the host-side provider endpoint:

```yaml
llm:
  model: ollama/llama3.1
  api_key: ""
  api_base: "http://127.0.0.1:11434"
```

In Fire mode, the guest calls the host-side LLM proxy. The guest does not need
direct access to host loopback ports.

### Provider Behaviour

The remaining `llm` keys tune how the provider is called rather than which model
answers:

```yaml
llm:
  timeout_seconds: 60
  max_retries: 2
  structured_output: native
  native_tool_choice: auto
  native_fallback_to_prompt: true
  native_probe: true
  provider_settings: {}
```

- `timeout_seconds`: per-request deadline handed to the provider.
- `max_retries`: how many times a failed request is retried (LiteLLM's
  `num_retries`).
- `structured_output`: `native` asks for the action schema through the
  provider's own tool/function calling; `prompt` always injects the schema into
  the messages and parses the reply text. `prompt` is the portable fallback for
  endpoints with no tool-calling support.
- `native_tool_choice`: how firmly native mode asks for a call. `auto` (the
  default) lets the model decide, and think, before making its one tool call;
  current frontier models need it, and some (Anthropic's Opus 5.5, Sonnet 5.5
  and Fable) reject a forced call with a 400. `required` and `forced_function`
  force a call, for small models that will not call a tool otherwise. `none` is
  treated as `required`, since an execution step has no valid answer but a tool
  call. A reply without a tool call is still rejected, never parsed as prose.
  Every native request also asks for at most one call per turn
  (`parallel_tool_calls: false`) where LiteLLM reports the provider supports
  it; elsewhere a reply with several calls is rejected with the reason.
- `native_probe`: when true, the first structured call probes the tool-choice
  modes once per session and caches the one the endpoint accepts, so an
  unsupported mode costs one failed request rather than one per turn. A forced
  mode that the endpoint rejects steps down (`forced_function`, then
  `required`, then `auto`) before falling back to schema-in-prompt. The probe
  gets the configured `timeout_seconds` and a token budget wide enough for a
  reasoning model to reach its tool call, and only a rejection or a reply
  carrying no tool call counts as an answer: a timeout, a 5xx or a connection
  failure is reported as a request error and probed again next turn rather than
  being read as "this endpoint has no tool calling". The host prints the
  resolved mode to the terminal when the probe finishes
  (`native tool-calling probe: mode=auto`), and a fallback to schema-in-prompt
  as a warning with its reason, so the operator can see which mode a session
  runs in.
- `native_fallback_to_prompt`: what happens when no native mode works. True
  falls back to schema-in-prompt; false surfaces the provider's error instead of
  silently changing how the model is asked. The resolved mode is logged at INFO
  and every fallback at WARNING with the reason, so a session that stops using
  native tool calling says so.
- `provider_settings`: extra keyword arguments passed straight to LiteLLM.
  Reserved names that the keys above already own (`model`, `api_key`,
  `max_tokens`, `temperature`, `timeout`, `num_retries`) are rejected at load.

## Context Window

```yaml
context:
  token_budget: 16000
  summary_threshold: 10
```

- `summary_threshold`: how many history events stay in the prompt verbatim.
  Anything older is folded into the rolling summary, which is a sectioned
  checkpoint (goal, constraints, progress, decisions, next steps, critical
  context) updated in place rather than rewritten.
- `token_budget`: the ceiling on the prompt strangeClaw assembles: instructions,
  goal, plan, activated skills and history. The tool definitions travel with
  each provider call outside that prompt (as native tools, or one injected
  message in prompt mode) and are not counted against it, so the provider's
  input is larger by a few thousand tokens for the default tool set. When a prompt exceeds the
  budget, the oldest raw events are dropped one at a time, then the summary,
  but the newest event, the observation the next decision depends on, is
  always kept; if the prompt is still over budget it is sent anyway. Any
  trimming is logged as a warning, and the prompt tells the model how many
  earlier events it can no longer see. A context-length rejection from the
  provider forces one compaction and exactly one retry; a second consecutive
  overflow fails the task rather than looping.

## Tools

Enable or disable tools in `config.yaml`:

```yaml
tools:
  shell: true
  web_search: true
  web_fetch: true
  http_request: true
  file_read: true
  list_dir: true
  file_write: true
  file_edit: true
  shell_sessions: false
  spawn_subagent: false
```

Disabled tools are removed from the model-facing action surface. `spawn_subagent`
is an orchestration capability rather than a normal tool; see
[Subagents](#subagents).

`shell_sessions` is one toggle for four tools — `shell_start`, `shell_poll`,
`shell_write`, `shell_kill` — because they are four verbs on a single capability:
running a command the agent does not wait for. It is off by default, and the four
names are *not* config keys: writing `tools.shell_start: true` is reported as an
unknown tool name and ignored, so the group toggle is the only way to grant them.
See [Shell Sessions](#shell-sessions).

The four file tools — `file_read`, `list_dir`, `file_write`, `file_edit` — all
name paths, and every path they are given is checked against a root allowlist
before anything is opened. Paths must be absolute, with no `..` segment and no
leading `~`; anything outside the roots is refused with a message that quotes
only the string the model supplied, never the resolved host path. `file_write`
and `file_edit` additionally refuse to write through a symlink. If the root
allowlist cannot be built, all four tools are removed from the action surface and
the reason is logged — a misconfigured root never silently widens or narrows what
the agent may touch. The allowlist itself is configured under
[`files`](#files).

## Files

The `files` section configures the root allowlist the four file tools check every
path against, plus the three budgets they answer to:

```yaml
files:
  allowed_roots: ["~/projects/notes", "./workspace"]
  max_read_chars: 20000      # default file_read window; per-call ceiling is 200000
  max_write_bytes: 1048576   # largest single file_write payload
  max_list_entries: 500      # entries one list_dir call may return
```

The whole section is optional, and so is `allowed_roots` inside it — the caps
default to the values above, and the roots default per mode:

| Mode | Default roots |
| --- | --- |
| Fire | `/output`, `/workspace`, `/tmp/strangeclaw-work` — fixed mount points inside the microVM |
| Yolo | `<cwd>/workspace` plus this session's outputs directory, `~/.strangeclaw/sessions/<id>/outputs` |

`$HOME` is never a default root in Yolo: a default that resolves to the home
directory is refused at startup rather than used, so widening that far has to be
an explicit `allowed_roots` entry. In Yolo the session outputs directory is
*always* a root — it is appended to a configured `allowed_roots` when no listed
root already contains it — because every prompt tells the agent to leave the
user's files there and the adapter exports what it finds. In Fire the roots are
guest paths, nothing is appended, and an `allowed_roots` that omits `/output`
therefore leaves the agent unable to write the directory its artefacts are copied
back from. At most 16 roots either way, and no root may be `/` or contain a `..`
segment.

**`~` and relative roots are host-only, and are resolved on the host.** In Yolo
the roots name directories on the machine the operator is sitting at, so `~`,
`~user` and a path relative to the process cwd are expanded and resolved once, at
config load, and the section is rewritten with the absolute results. Nothing
downstream — no prompt, no tool, no policy check — ever sees a tilde. In Fire the
roots name mount points inside the microVM, where neither spelling means
anything and expanding one would put a *host* directory name into the guest's
payload, so both are refused at config load with a message saying so. A missing
or unrecognised `mode` is treated as Fire, the conservative reading.

In Fire mode the validated `files` section crosses to the guest via MMDS: the
roots as the strings the host checked, the caps as integers. The guest builds its
own `PathPolicy` from them, so `files.allowed_roots` is a live knob in both modes
rather than a host-only one.

Everything in this section fails closed. A malformed value — a non-mapping
section, an unknown key, a non-absolute or `..`-bearing root, more than 16 roots,
a cap that is not a positive integer or a `max_read_chars` above the 200000
ceiling — is a fatal config error at startup, never a fallback to a wider
default. If a runtime is nonetheless handed a root list it cannot build (a config
that never went through validation, say), all four file tools drop out of the
action surface with the reason logged, and the other tools keep working.

## Shell Environment

The `shell` tool does not inherit the agent process environment. It builds the
child environment from a fixed allowlist — `PATH`, `HOME`, `LANG`, `TERM`, `TZ`
— so a value exported only as an environment variable (a one-shot token from a
wrapper script, for example) is not readable by a model-authored command.

Add extra variables an operator wants forwarded:

```yaml
shell:
  env_passthrough: []
```

Names listed here are appended to the allowlist. An allowlisted name that is
absent from the parent environment is left unset in the child rather than being
passed as an empty string.

The model can also set variables per call with the tool's `env` argument (at
most 32 entries, values under 4 KiB). Those are layered on top of the inherited
allowlist, and are filtered by a denylist of glob patterns matched
case-insensitively against the upper-cased name:

```yaml
shell:
  env_denylist: ["*KEY*", "*TOKEN*", "*SECRET*", "*PASSWORD*", "AWS_*", "GOOGLE_*"]
```

The two lists compose: the allowlist decides what the child *inherits*, the
denylist decides what the model may *add*. A rejected key comes back as an error
observation naming the pattern that matched. Setting `env_denylist` replaces the
default list; a malformed value falls back to the default with a warning rather
than to no denylist at all. It is a naming heuristic, not a secret detector.

This is least-privilege hygiene, not an isolation boundary: Yolo mode runs
directly on the host, and the shell tool can still read any file the operating
system user can read. Use Fire mode when isolation is the requirement.

## Shell Output

`shell` results are capped, with the head and the tail of each stream kept and
the middle dropped — errors live at the end, so a head-only cut is the wrong
shape:

```yaml
shell:
  max_output_chars: 8000
```

The budget is split evenly between head and tail, per stream. A single call may
raise or lower it with the tool's `max_output_chars` argument; values above the
hard ceiling of `100000` are clamped, with a notice on stderr.

When a stream is cut, the truncated text carries a notice stating what was
omitted and where to find it, and the **full** stream is written inside the
sandbox to `<output_dir>/.logs/<task>-<n>.out` (or `.err`, mode `0700`). The
observation also carries `full_stdout_path` / `full_stderr_path`, so the model
can `sed`, `grep` or `wc` its own log in a following `shell` call. These spill
files are scratch: they are cleared at task start and on stop, and excluded from
the `done.files` export.

> **Deprecated:** `context.max_output_chars` was validated and shipped to the
> guest but read by no code. It is accepted for one more release — it logs a
> warning and maps onto `shell.max_output_chars` when that key is unset — and
> will then be removed. Move the value to `shell.max_output_chars`.

## Shell Sessions

`tools.shell_sessions` (off by default) adds four tools that run a command the
agent does not wait for: `shell_start` returns a `session_id` and a `pid` at once,
`shell_poll` reads whatever output the session produced since the last poll,
`shell_write` sends it stdin, and `shell_kill` stops its process group. This is
the tool group for a dev server, a full test run, or a program that prompts —
everything the one-shot `shell` tool cannot host, because its `timeout_seconds`
kills anything that outlives it and blocks the loop until it does.

```yaml
shell:
  max_sessions: 3
  session_buffer_bytes: 262144
  session_max_seconds: 900
```

`max_sessions` counts only *running* sessions, so a finished one holds no slot and
starting past the limit is an error observation naming it.
`session_buffer_bytes` is the per-session cap on output nothing has read yet: past
it the oldest bytes are dropped and counted in each poll's `dropped_bytes`, so a
runaway process costs a bounded amount of memory and the model is told what it
missed rather than being quietly lied to. It must be at least 1024 bytes.
`session_max_seconds` is the wall-clock limit a watchdog enforces, which is what
stops a forgotten server from running for the rest of the day.

A poll returns at most `shell.max_output_chars` characters (overridable per call
with `max_chars`, up to the same `100000` ceiling as `shell`). Output beyond that
is *not* dropped: it stays buffered and `has_more` tells the model to poll again.
`wait_seconds` lets a poll block for up to 30 seconds, returning the moment new
output arrives or the command exits, so waiting is voluntary and bounded.
`shell_poll` with no `session_id` lists every session with its id, pid, command
and state — the cheap way to recover an id the model lost track of.

Sessions are per-agent and per-task: each agent (a subagent included) owns its own
set, so a child can never see or kill a parent's session, and every session is
killed and forgotten at task start and on stop. Nothing survives a task.

In Fire mode these three limits cross into the guest with the rest of the `shell`
block, since that is where the sessions run.

## Web Search

`web_search` uses `config.yaml` for endpoint selection and
`~/.strangeclaw/secrets.yaml` for optional credentials.

Brave example:

```yaml
web_search:
  endpoint: "https://api.search.brave.com/res/v1/web/search"
  format: "brave"
  max_results: 10
```

Credential entry:

```yaml
credentials:
  _web_search:
    auth_type: header
    header_name: X-Subscription-Token
    token: "..."
    allowed_hosts: ["api.search.brave.com"]
    allowed_methods: [GET]
    allowed_paths: ["/*"]
```

SearXNG example:

```yaml
web_search:
  endpoint: "http://localhost:8080/search"
  format: "searxng"
  max_results: 10
```

For unauthenticated local SearXNG, keep a `_web_search` entry so the broker has
an explicit host/path policy. Use a non-secret placeholder token such as
`unused-local-searxng-token`. The entry must name the endpoint's port, because
a bare host allows only the scheme's default port (see
[`allowed_hosts`](#secrets) below):

```yaml
credentials:
  _web_search:
    auth_type: header
    header_name: X-Subscription-Token
    token: "unused-local-searxng-token"
    allowed_hosts: ["localhost:8080"]
    allowed_methods: [GET]
    allowed_paths: ["/*"]
    allowed_schemes: [http]
```

If `web_search.endpoint` names a scheme, host or port the `_web_search` policy
would refuse, the host logs a warning at startup naming the entry to add, for
example `add "localhost:8080" to allowed_hosts`.

SearXNG must allow JSON output:

```yaml
search:
  formats:
    - html
    - json
```

No config keys changed for multi-query search. A `web_search` call may pass
`queries` (up to four strings) instead of a single `query`, plus `domains` (up
to 10 hostnames) and `recency_days` to filter every query in the group. Each
query in the list is still its own broker request, checked and rate-limited
independently against the same `credentials._web_search` policy above, so a
`rate_limit` set there is consumed once per query, not once per call. If the
limit is hit partway through the group, the broker stops and the observation's
`partial` flag is true, naming only the queries still needed in a retry.

## Web Fetch

The host broker returns the raw HTTP response as decoded text; the guest decides
how to read it.

```yaml
web_fetch:
  max_response_bytes: 524288   # bytes retained from the response body
  max_output_chars: 20000      # ceiling on characters returned to the model per call
```

`max_response_bytes` caps what the broker retains; `max_output_chars` caps what
one tool call may put in front of the model. The per-call default is
`shell.max_output_chars`, so both tools answer to one number; a call asking for
more than `max_output_chars` is clamped to it and told so via
`max_chars_clamped_to` in the observation.

The tool takes `url` plus four reading arguments, all handled inside the
sandbox:

- `extract`: `text` (default), `markdown`, or `raw`. `text` and `markdown` run
  the stdlib HTML extractor (`agent/textextract.py`) over the body, resolving
  relative links against the fetched URL; `raw` returns the body untouched.
- `offset`: character offset into the extracted text to start reading at.
- `max_chars`: how much to return, bounded as above.
- `find`: a case-insensitive literal substring (1–200 characters). Returns up to
  10 windows of ±300 characters around each match, each with its `char_offset`,
  in place of `body`. `offset` sets where the search starts.

The model receives `success`, `status_code`, `headers`, `extract`, `offset`,
`chars_returned`, `total_chars`, `has_more`, `truncated_by_broker`,
`from_cache`, and `body` (or `matches`). `from_cache` is true when the page
came from the guest-side cache, so a paging or `find` call that made no broker
call says so in the journal. `headers` is minimized to `content-type`, `content-length`, and
`last-modified`; the rest is token cost the model cannot act on. A broker
failure envelope is passed through unchanged.

`extract: raw` with no reading arguments returns the broker's envelope verbatim
(`success`, `status_code`, `headers`, `body`, `truncated`), which is what
`web_fetch` returned before the reading arguments existed.

Fetched pages are cached in the guest: at most three URLs, each within
`max_response_bytes`, evicted least-recently-used, and cleared at every task
boundary. Paging or searching a URL already read makes no broker call, so a
document cannot change under you mid-read. Nothing about the cache crosses the
host/guest boundary.

## External API Integrations

All HTTP egress for `http_request`, `web_fetch`, and `web_search` goes through
the host-side request broker.

For authenticated APIs, the model calls `http_request` with an integration name:

```json
{
  "integration": "github",
  "method": "GET",
  "url": "https://api.github.com/user/repos",
  "headers": {},
  "body": null
}
```

The broker executes the call only if `~/.strangeclaw/secrets.yaml` contains a
matching `credentials.github` entry. It validates method, host, path, protected
headers, response size, and rate limits before injecting credentials.

Integration auth supports `bearer` and `header` modes. Query-string credential
injection is not supported.

## Public URL Policy

`http_request` calls that name no integration, and every `web_fetch` call, run
under the broker's public policy:

```yaml
broker:
  public_policy:
    enabled: true
    allowed_methods: [GET]
    max_response_bytes: 524288
    denied_hosts:
      - metadata.google.internal
      - "*.internal"
      - "*.local"
      - localhost
      - 169.254.169.254
```

`denied_hosts` is a list of case-insensitive `fnmatch` globs matched against the
URL's hostname **before** DNS resolution is attempted, so a denied name never
gets a DNS answer that could point at internal infrastructure. It is checked on
the initial request and again on every redirect hop. The hostname matched,
resolved and pinned is the one `requests` sends (internationalised names in
their `xn--` form, and a Unicode pattern is converted to match); a URL whose
host Python's parser reads differently, or that carries userinfo, is refused.
Public requests and `web_fetch` carry no credential, so unlike a named
integration they may reach any port.

Setting `denied_hosts` **replaces** the default list shown above; it does not
extend it. Omit the key to keep the default. A value that is not a non-empty
list of non-empty strings (an empty list included) is treated as
misconfiguration: the broker logs a warning and uses the default list, so a
typo can never widen egress.

Hosts that pass the denied-host list are then resolved and every resolved
address is checked against the blocked address classes (private, loopback,
link-local, multicast, unspecified, and their IPv4-mapped IPv6 forms). The
approved address is pinned for the connection — see
[`docs/security-notes/K1.md`](security-notes/K1.md).

## Secrets

Create the host-side secrets file from the example:

```bash
cp secrets.example.yaml ~/.strangeclaw/secrets.yaml
chmod 600 ~/.strangeclaw/secrets.yaml
```

Common entries:

- `credentials._web_search` for Brave or SearXNG-backed `web_search`.
- `credentials.notion` for the Notion skill.
- `credentials.github` for the GitHub skill.

Policy fields in `secrets.yaml` are the authorization boundary. Keep
`allowed_hosts`, `allowed_methods`, and `allowed_paths` narrow.

`allowed_hosts` entries take one of these forms:

| Entry | Allows |
|---|---|
| `api.example.com` | that host on the scheme's default port only (443 for https, 80 for http) |
| `api.example.com:8443` | that host on port 8443 only |
| `api.example.com:*` | that host on any port |
| `[::1]`, `[::1]:8080`, `[::1]:*` | an IPv6 literal, with the same three port forms |

The host part is a case-insensitive `fnmatch` glob (`*.example.com:8443`).
Because it is `fnmatch`, `*` also matches dots: `10.0.0.*` matches
`10.0.0.evil.example`, and `api.github.*` matches any domain that begins with
`api.github.`, so anchor a pattern on the right, as in `*.example.com`. An
unbracketed entry with more than one colon is read as an IPv6 literal with no
port. A port is a number from 1 to 65535. An explicit default port in a URL
(`https://api.example.com:443/`) matches a bare entry. Internationalised
hostnames may be written in Unicode or in their `xn--` form; they are compared
in the `xn--` form `requests` sends, so a non-ASCII label cannot also hold a
glob character. A malformed entry makes its integration unusable: it is
skipped at startup with a warning naming the entry.

The broker judges the scheme, host and port from the URL as `requests` will
send it and refuses a URL that Python's own URL parser reads differently, so a
backslash or other trick in the authority cannot send the credential to a
host the policy did not name. A URL with userinfo (`user:password@`,
`user@`, `:password@`) is always refused, for named integrations and public
requests alike, because `requests` would otherwise replace the injected
credential with the URL's own; the denial echoes the URL with its userinfo
redacted, or a fixed placeholder when the URL cannot be read well enough to
find where the userinfo ends.
A request must match `allowed_paths` both as written and as it will be sent,
and a path with a `.` or `..` segment (literal or percent-encoded), an encoded
slash or backslash (`%2F`, `%5C`) or a literal backslash is refused, so a glob
such as `/repos/*` cannot be escaped with `/repos/../`.

## Skills

If `skills` is omitted, strangeClaw defaults to:

```yaml
skills:
  directory: ./skills
  max_file_chars: 20000
  max_activated: 6
```

Skills are loaded from `skills.directory`. Reference files read through
`agent_read_skill_file` are paged: each call returns up to `max_file_chars`
characters starting at `offset` (both optional, default `0` and
`max_file_chars`), and the observation's `has_more`/`total_chars` tell the
model whether to read another page.

`max_activated` caps how many skills may be activated for one task, counting
both the plan's `referenced_skills` and any activated mid-task with
`agent_activate_skill`. Activating past the cap returns an error observation
instead of growing the execution context without bound; the model keeps working
with what is already activated, or replans with a smaller set. The default is
`6`.

A skill whose `SKILL.md` cannot be loaded is skipped rather than fatal, and the
reason is recorded as a coded diagnostic (`missing_name`,
`missing_description`, `invalid_frontmatter`, `unreadable`, `duplicate_name`, or
the load-anyway warning `name_mismatch`). A one-line summary such as
`4 skills loaded, 1 skipped: notion (missing_description).` appears in the
planning prompt, in the `agent_list_skills` observation, and in the agent log,
so a broken skill is distinguishable from an absent one.

## Subagents

Subagents are disabled by default and gated by two switches. Both must be true
before the parent can delegate to a child:

```yaml
tools:
  spawn_subagent: false    # the model can see the capability

subagents:
  enabled: false           # the runtime will run a child
  max_children_per_task: 3
  max_iterations: 20
  timeout_seconds: 600
  max_context_chars: 20000
  max_result_chars: 20000
  max_files_bytes: 10485760
  journal_events: summary  # none | summary | full
```

Fields:

- `max_children_per_task`: total children one task may spawn, across all its
  turns (not a batch size — each `spawn_subagent` is one decision).
- `max_iterations`: child loop cap; a per-call `max_iterations` is clamped to it.
- `timeout_seconds`: child time budget, enforced at iteration boundaries; a
  per-call `timeout_seconds` is clamped to it.
- `max_context_chars`: cap on the parent-supplied context passed to a child.
- `max_result_chars`: cap on the child report the parent observes.
- `max_files_bytes`: cap on total child output bytes; an oversize child output
  becomes a bounded failure observation.
- `journal_events`: how much child-event detail rides in the observation and
  journal (`none`, `summary`, or `full`); all modes are bounded.

Children run sequentially in the same sandbox/session as the parent, with a
subset of the parent's tools, inherit the parent's `approval_mode`, and cannot
ask the user. In this release
subagents help with context economy and focus, not speed. See
[Architecture](architecture.md#subagents) for the runtime model and guidance.

## Coordinator

```yaml
coordinator:
  max_active_sessions: 8
```

`max_active_sessions` caps how many sessions may be active at once across every
adapter. In Fire mode an active session holds a running microVM, so this is the
knob that bounds host memory and tap devices, not just bookkeeping.

## Session Journal

```yaml
session_journal:
  enabled: false
  max_bytes: 1048576
```

When `enabled` is true, each session appends redacted events to an
`events.jsonl` in its session directory. `max_bytes` is a hard cap per journal
file: the oldest whole lines are dropped to stay under it, so the journal keeps
the most recent events instead of growing without limit. Journal writes are
fail-open — a write error never affects the run. Off by default.

## Host Services

If `host_services` is omitted, strangeClaw defaults to:

```yaml
host_services:
  llm_timeout_seconds: 120
  llm_max_request_bytes: 2097152
  max_frame_bytes: 4194304
```

- `llm_timeout_seconds` is how long the guest waits for a host-proxied model
  call. It crosses into the guest through MMDS, as does `max_frame_bytes`.
- `llm_max_request_bytes` is a policy cap on a decoded LLM proxy request. It is
  checked after the frame has been buffered and parsed, so it limits what the
  host will act on, not what the host will buffer.
- `max_frame_bytes` is the resource guard. Both ends of the transport read
  newline-delimited JSON, and the receive buffer is instance state that survives
  read timeouts, so a peer that never sends a newline would otherwise grow the
  buffer without limit. When the buffer passes this cap with no delimiter, the
  reader resets its decoder state, drops the connection, and raises; the failed
  stream is never resumed. It must be greater than `llm_max_request_bytes`,
  since it bounds the whole JSON event envelope around the largest legitimate
  payload — a config where the operator sets both keys in conflict is rejected
  at load time. When `max_frame_bytes` is left out, it is derived as
  `max(4194304, llm_max_request_bytes * 2)`, so raising `llm_max_request_bytes`
  alone keeps loading and still leaves headroom for the envelope.

The host reader is the security-critical direction: it is fed by bytes from the
guest, across the microVM trust boundary, and the host may be running other
sandboxes. The guest-side reader is capped symmetrically at the same configured
value: `max_frame_bytes` is published to the guest through MMDS, so the two ends
cannot diverge. A guest booted by a host that predates the key falls back to the
built-in 4 MiB default.

## Fire Mode

The `firecracker` section is read only in `mode: fire`; see
[Fire Mode](fire-mode.md) for the runtime picture.

```yaml
firecracker:
  binary: /usr/local/bin/firecracker
  kernel: ./firecracker/kernel/vmlinux
  rootfs: ./firecracker/rootfs/agent.ext4
  vcpu: 1
  mem_mb: 512
  host_iface: null
  boot_timeout: 30
  tap_subnet_base: "172.16.0.0"
  log_export:
    enabled: false
    max_bytes: 32768
  lifecycle_status_messages: true
  session_idle_timeout_seconds: 1800
```

- `binary`, `kernel`, `rootfs`: paths to the Firecracker executable, the guest
  kernel image, and the guest root filesystem built by
  `scripts/build-fire-rootfs.sh`.
- `vcpu`, `mem_mb`: per-VM CPU and memory allocation.
- `host_iface`: the host network interface guest traffic is NATed out of.
  `null` auto-detects it from the default route.
- `boot_timeout`: seconds to wait for the guest's `agent_ready` before the
  startup is treated as failed.
- `tap_subnet_base`: base address for the per-VM tap subnets.
- `log_export`: when `enabled`, a sanitized tail of the Firecracker runtime log
  (at most `max_bytes`) is written into the session's outputs as a diagnostics
  artifact.
- `lifecycle_status_messages`: whether host-side sandbox start/teardown status
  is surfaced in adapter output.
- `session_idle_timeout_seconds`: idle VMs are stopped after this many seconds;
  `0` disables reaping and keeps VMs until the process exits.

## Telegram

1. Create a bot with `@BotFather` and copy the token.
2. Configure:

   ```yaml
   adapters:
     enabled: [telegram]

   telegram:
     token: "123456789:AA..."
     local_mode: true
     allowed_chat_ids: []
   ```

3. Run:

   ```bash
   .venv/bin/python -m main
   ```

`telegram.allowed_chat_ids` behavior:

- Empty or missing: any Telegram chat can use the bot.
- Non-empty: only listed chat IDs are allowed.

Output caps bound what one task may upload back to a chat:

```yaml
telegram:
  max_output_total_bytes: 52428800
  max_output_file_bytes: 10485760
```

`max_output_file_bytes` is the per-file limit and `max_output_total_bytes` the
limit across all files from one task. Files over either cap are skipped, and the
chat gets one notice naming both limits in megabytes.

When the agent asks for clarification with options, Telegram sends the question
with an inline keyboard: one button per option, with the option descriptions in
the message body. Tapping a button submits that option's label as the reply
verbatim; the message is then edited to show the choice and the buttons are
removed. Buttons from an earlier prompt are dead: each prompt carries a fresh
token, and a stale tap is answered "This choice has expired." without submitting
anything. Taps from a chat outside `telegram.allowed_chat_ids` are refused the
same way plain messages are. A typed reply is still accepted while buttons are
live unless the agent set `allow_free_text: false`, in which case the chat is
asked to pick an option instead. No configuration keys were added.

## Multiple Adapters

Enable multiple adapters in one process:

```yaml
adapters:
  enabled: [cli, telegram]
```

Notes:

- `--resume` is only allowed when exactly one adapter is enabled.
- In multi-adapter mode, Telegram session IDs are namespaced as
  `telegram-<chat_id>`.
