# Fire Mode

Fire mode runs the strangeClaw agent inside a Firecracker microVM. The host owns
adapters, session coordination, Firecracker lifecycle, request-broker policy, and
LLM provider access. The guest owns the agent loop and enabled tools.

## Session Model

- One Firecracker VM runs per active session.
- The first task in a session starts the VM and waits for `agent_ready`.
- Follow-up tasks in the same session reuse the running VM.
- Files, installed tools, and other guest filesystem changes persist between
  tasks in the same session.
- Agent execution state resets per task; continuity is carried by `task.state`
  and by files that remain in the guest.
- Idle VMs are stopped after `firecracker.session_idle_timeout_seconds`
  seconds. The default is `1800`; set `0` to disable idle reaping.
- A new session starts from a fresh per-session rootfs copy. Fire mode does not
  support `--resume` across sessions.

The coordinator owns VM lifecycle. Task workers drive one task at a time and do
not stop the session VM when a task completes. `stop_session` and coordinator
shutdown stop the VM explicitly: the sandbox first sends the guest a `stop`
event and gives it a few seconds to exit on its own, then closes the vsock and
shuts the VM down. An idle guest whose transport closes anyway exits quietly;
the `=== STRANGECLAW GUEST FATAL ===` console marker is reserved for a crash
during a task.

## Guest Internet

The guest has full NAT internet access through the host TAP device and
Firecracker network configuration. DNS is provided through the MMDS-delivered
network settings and written into the guest resolver config during boot.

The broker is not an internet access controller. Its job is credential injection
and policy enforcement for broker-backed tools:

- `http_request`
- `web_fetch`
- `web_search`

Unauthenticated public internet access can still happen directly from the guest
through enabled tools such as `shell`.

## File Roots

`file_read`, `list_dir`, `file_write`, and `file_edit` are checked against a
root allowlist before anything is opened. In Fire mode the roots are fixed
guest mount points, not paths chosen from the host: `/output`, `/workspace`,
and `/tmp/strangeclaw-work`. The guest entrypoint creates all three at boot,
so they exist before the agent runtime starts. An operator-configured
`files.allowed_roots` that omits `/output` leaves the file tools unable to
write the directory its artefacts are copied back from, though `shell` still
can. See [Configuration](configuration.md#files) for the caps and the full
root-resolution rules.

## Host Services

Fire mode uses the same host-services channel for broker calls and LLM calls.
The guest sends `broker_request` events over the existing vsock JSONL stream; the
host returns matching `broker_response` events. These transport events are not
shown to adapters and are not written to session state.

Registered services:

- `broker`: request broker for HTTP/search/API tool calls.
- `llm`: host-side LLM service used by the Fire guest.

The guest receives `host_services.llm_timeout_seconds` so it can wait long
enough for host-proxied model calls, and `host_services.max_frame_bytes` so its
transport bounds frames at the configured value. `host_services.llm_max_request_bytes`
is host-only and enforced by the LLM service before provider calls.

Both ends of the vsock stream cap a single newline-delimited frame at
`host_services.max_frame_bytes` (4 MiB by default) while bytes are being
buffered. A guest that never sends a newline therefore fails the host reader
fast instead of growing the host process's buffer without limit, and EOF with a
partial frame buffered is reported as a truncated frame rather than dropped. On
either failure the reader resets its buffer, closes the vsock connection, and
never resumes that stream. Both ends enforce the same configured number: the
cap rides into the guest through MMDS, and a guest whose host did not publish it
falls back to the built-in 4 MiB default.

## LLM Proxy

Fire guests use `LLMProxyRuntime`. The guest does not need LiteLLM or provider
configuration. It forwards `complete` and `count_tokens` requests to the host
`llm` service, and the host process calls the configured LiteLLM provider.

Local models work through the same proxy. For Ollama, configure the host:

```yaml
llm:
  model: ollama/llama3.1
  api_key: ""
  api_base: "http://127.0.0.1:11434"
```

The guest never needs access to host loopback ports. If the host LLM service
times out or returns an error, the proxy raises `LLMRuntimeError`; the agent
turns that into an `agent_decision_error` observation, appends it to history, and
lets the model decide the next step on a later turn.

## Subagents

When subagents are enabled, a child agent runs inside the **same** Firecracker VM
and session as the parent. It shares the guest filesystem (so it can read files
an earlier task or the parent created in the same session) and uses the **same**
host-side broker and LLM proxy as the parent. This introduces no host
credentials and no new host permissions: credential injection and LLM provider
access stay host-only, exactly as for the parent.

Children run one at a time, synchronously, so their broker and LLM calls use the
same vsock host-services channel with never more than one outstanding request.
`broker_request`/`broker_response` events and the child's internal events are not
shown to adapters and are not written to session state. Non-secret `subagents`
settings are delivered to the guest via MMDS; credentials and the LLM API key are
not. See [Architecture](architecture.md#subagents) for the full model.

## Request Broker

All authenticated API access goes through the host request broker. Credentials
live in `~/.strangeclaw/secrets.yaml` under `credentials.<name>`. The model can
request an integration by name, for example:

```json
{
  "integration": "github",
  "method": "GET",
  "url": "https://api.github.com/user/repos",
  "headers": {},
  "body": null
}
```

The broker validates the requested method, host, path, protected headers,
response-size cap, and rate limit before injecting credentials. Denials are
returned as observations for the model to reason about. Token values are redacted
before any broker result leaves the host broker.

`web_fetch` is intentionally a pass-through tool. It returns the HTTP response
as:

```json
{
  "success": true,
  "status_code": 200,
  "headers": {},
  "body": "<decoded UTF-8 response body>",
  "truncated": false
}
```

The host does not parse HTML, extract text, summarize content, or special-case
PDFs/images. If the agent needs content processing, it should do that inside the
guest with enabled tools.

`web_search` remains normalized because it consumes known search API JSON
formats. Results are returned as `{title, url, snippet}` items.

## Credential Isolation

Host-only:

- LLM provider credentials from `config.yaml`.
- External API/search tokens from `~/.strangeclaw/secrets.yaml`.
- Broker policy records and injected outbound request headers.
- `host_services.llm_max_request_bytes`.

Guest-visible:

- Tool toggles and loop/context settings.
- Non-secret `web_search` settings: endpoint, format, max results.
- `web_fetch.max_response_bytes`.
- The validated `files` section: `allowed_roots`, `max_read_chars`,
  `max_write_bytes`, `max_list_entries`.
- `shell.max_sessions`, `shell.session_buffer_bytes`, `shell.session_max_seconds`.
- `skills` settings.
- `host_services.llm_timeout_seconds`.
- Network settings needed to configure guest NAT/DNS.

MMDS contains no secret values. Fire startup calls `_assert_no_secrets()` before
writing MMDS data; it checks both integration token values and the configured LLM
API key value. Broker responses are also recursively redacted before they become
tool observations, action events, history, or persisted session state.

## Rootfs Rebuilds

Build the Fire rootfs with:

```bash
bash scripts/build-fire-rootfs.sh
```

Rebuild whenever guest code, built-in skills, guest dependencies, or
`firecracker/rootfs/entrypoint.sh` changes. A rebuild is especially required
after changes to:

- The guest config file path or MMDS payload shape.
- Guest network bootstrap in `entrypoint.sh`.
- Agent loop, tool, skill, transport, or proxy code copied into the guest.
- The `firecracker/rootfs/Dockerfile` package list.
- Guest Python dependencies.
- Built-in skills under `skills/`.

The image now also installs `git` in the guest rootfs and `pytest` into the
guest's agent venv. These are for the model's own work inside the sandbox, not
for the agent runtime: `checkpoint-and-resume` patches work out with `git`, and
the venv is first on the model's `PATH`, so `pytest` and `python3 -m pytest`
both work for `code-project`'s test runner. A rootfs built before this
milestone (K2) does not have either and must be rebuilt, since guest code and
the bundled skills both changed.

## Common Failures

`_web_search` absent:
The `web_search` tool returns a broker denial. Add `credentials._web_search` to
`~/.strangeclaw/secrets.yaml` with host/path policy matching your configured
search endpoint.

`credentials.<name>` absent:
Authenticated `http_request` calls with that integration name are denied. Add the
credential record and narrow policy fields in `secrets.yaml`.

Policy denied:
The broker returns `policy_denied` with the requested method, requested URL, and
reason. The model should not retry the same denied request unchanged.

Rate limited:
The broker returns `rate_limited`. The model can wait and retry once, or report
the limitation to the user.

LLM proxy timeout or service failure:
The guest observes `agent_decision_error` with category `llm_runtime_error`.
This is a model-visible observation, not a transport crash.

VM not ready:
If `agent_ready` is not received before `firecracker.boot_timeout`, Fire startup
fails with boot diagnostics including Firecracker log tail where available.

Stale Fire resources:
After abnormal host termination, inspect with:

```bash
sudo bash scripts/cleanup-fire.sh --dry-run
```

Then remove strangeClaw-owned resources with:

```bash
sudo bash scripts/cleanup-fire.sh
```
