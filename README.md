# strangeClaw

**A self-hosted autonomous agent that runs inside a Firecracker microVM — so it can plan, write code, and call tools without ever touching your host filesystem, your LLM credentials, or your API secrets.**

strangeClaw is a small autonomous agent built from scratch (no agent framework) as a way for me to understand how these systems actually work — and then to try a security idea that seemed worth exploring: what if the agent runs behind a real VM boundary, and credentials never enter the environment it controls?

In **Fire mode**, the agent loop runs inside a Firecracker microVM with no host filesystem access and no secrets. When it needs an authenticated API call, the request goes to a **host-side broker** that checks policy, injects credentials, redacts the response, and hands back only the result. The agent observes denials instead of holding keys. Risky work stays inside the VM.

> **Status:** Work in progress, not production-ready. It's a personal project, but a working one — Yolo mode, Fire mode, the request broker, file tools, background shell sessions, and optional sequential subagents all run today.
>
> **Next up:** consent, a host-side approval gate for actions with real-world consequences (spending, account changes, publishing), on top of the VM and broker boundaries that already exist.

## Why This Exists

The project is a way for me to learn by building. I wanted to build my own agent
loop instead of using an agent framework, then use that as a base to try security
ideas that seemed worth exploring.

The main security experiment is running the agent inside a **Firecracker
microVM**, so commands and tools run behind a VM boundary instead of directly on
the host. The **request broker** is another part of that: keep API credentials
on the host, inject them only when a request passes policy, and let the agent
observe denials instead of giving it direct access to secrets.

## How it works

A strict agent loop — *Inspect → Choose → Act → Observe → Repeat* — that runs until the model finishes, asks for clarification, or replans. Two execution modes:

- **`yolo`** — direct host execution for trusted local workflows.
- **`fire`** — Firecracker microVM isolation with host-side credential brokering.


## Architecture

```text
HOST
┌────────────────────────────────────────────────────────────────┐
│ User / Adapter / Coordinator                                   │
│                                                                │
│ Host secrets.yaml ──► Request Broker ──► External APIs         │
│                    policy check                                │
│                    credential injection                        │
│                    response redaction                          │
│                                                                │
│ SANDBOX                                                        │
│ ┌────────────────────────────────────────────────────────────┐ │
│ │ Agent loop                                                 │ │
│ │ Inspect → Choose → Act → Observe → Repeat                  │ │
│ │                                                            │ │
│ │ Tools + skills context                                     │ │
│ │                                                            │ │
│ │ In Fire mode: no host filesystem, no API secrets,          │ │
│ │ no LLM credentials. Risky work stays inside the VM.        │ │
│ └────────────────────────────────────────────────────────────┘ │
└────────────────────────────────────────────────────────────────┘
```

## What It Supports

- A strict agentic loop: Inspect -> Choose -> Act -> Observe -> Repeat.
- Two execution modes:
  - `yolo`: direct host execution for trusted local workflows.
  - `fire`: Firecracker microVM isolation.
- CLI and Telegram adapters.
- Provider-agnostic LLM access through LiteLLM.
- Host-side LLM proxy in Fire mode, so LLM credentials stay off the guest.
- Host-side request broker for `web_search`, `web_fetch`, and `http_request`,
  with multi-query `web_search`: up to four independent searches, each
  policy-checked and rate-limited on its own, in one call.
- File tools (`file_read`, `list_dir`, `file_write`, `file_edit`) checked
  against a per-mode root allowlist before anything is opened.
- Background shell sessions (`shell_start`, `shell_poll`, `shell_write`,
  `shell_kill`) for a dev server, a long test run, or a program that prompts,
  behind one config toggle, off by default.
- Structured clarification: `agent_clarify` can offer tappable options instead
  of only a free-text question, rendered as numbered choices in the CLI and an
  inline keyboard in Telegram.
- Mid-task skill activation: the model can list the installed skills and
  activate one it only realized it needed partway through a task, without a
  full replan.
- Skills loaded from `skills/<name>/SKILL.md` using the Agent Skills format.
  Bundled skills split into supervision skills that encode a supervisor's
  judgment (`verify-work`, `human-in-the-loop`, `checkpoint-and-resume`),
  domain skills that supply the mechanics (`code-project`, `github`, `notion`,
  `web-research`), and an authoring skill for writing new ones
  (`skill-creator`).
- Optional sequential subagents: the agent can delegate a subtask to a child
  agent in the same sandbox (disabled by default).
- Per-session state, output files, optional event journals, and Fire runtime log
  export.

## Subagents

The agent can delegate a separable subtask to a child agent that runs in the
same sandbox and returns a single result. Subagents are **disabled by default**
and gated by two switches that must both be true:

```yaml
tools:
  spawn_subagent: false   # the model can see the capability
subagents:
  enabled: false          # the runtime will run a child
```

Children run **sequentially** (one at a time, in the parent's thread), use only a
**subset** of the parent's tools, cannot recurse, and cannot ask the user. In
this release they help with **context economy and focus, not speed** — a child
does noisy work in its own context and hands back a compact result, so the parent
can take on larger tasks without its own context collapsing. Parallel subagents
(the actual speedup) are future work. See
[Architecture](docs/architecture.md#subagents) and
[Configuration](docs/configuration.md#subagents).

## Quick Start

For a local trusted run:

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
mkdir -p ~/.strangeclaw
cp config.example.yaml ~/.strangeclaw/config.yaml
.venv/bin/python -m main
```

Set `mode: yolo` and your `llm` settings in
`~/.strangeclaw/config.yaml`. See [Setup](docs/setup.md) for the full
walkthrough.

## Documentation

- [Setup](docs/setup.md): install, configure, and run Yolo or Fire mode.
- [Architecture](docs/architecture.md): runtime model, agent loop, tools,
  skills, sessions, and security boundaries.
- [Configuration](docs/configuration.md): LLMs, web search, secrets,
  integrations, Telegram, and adapters.
- [Fire Mode](docs/fire-mode.md): Firecracker-specific behavior,
  troubleshooting, host services, credential isolation, and cleanup.

## Current Limitations

- Fire mode requires Linux with KVM plus elevated privileges for TAP and
  iptables management.
- Fire rootfs images must be rebuilt when guest code, built-in skills, or guest
  dependencies change.
- Fire mode does not support resume across sessions; files persist only while a
  session VM is running.
- `shell` and the background shell session tools (`shell_start`/`shell_poll`/
  `shell_write`/`shell_kill`, off by default) are powerful and high risk. Use
  Yolo mode only for trusted workflows, and review tool settings before
  running untrusted tasks.
- No consent or approval gate exists yet for actions with real-world
  consequences (spending, account changes, publishing); `approval_mode:
  review` only pauses once for plan review, it does not gate individual tool
  calls.
- The project is intended for local experimentation, not production deployment
  or multi-user SaaS.

## Future Work

- Expand the built-in skill set, especially for coding workflows, research, and
  personal knowledge work.
- Add more integration-focused skills and broker policy examples for common
  APIs.
- Improve custom skill delivery in Fire mode without rebuilding the rootfs.
- Add more adapters and better observability for session replay and debugging.
- Parallel subagents, building on the current sequential foundation.

## License

strangeClaw is licensed under the MIT License. If you find the idea useful, feel
free to use it, take it apart, change it, and build on it. See
[LICENSE](LICENSE).
