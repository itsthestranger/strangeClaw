# strangeClaw Skill Format

This is the exact contract `agent/skills.py` enforces, for when SKILL.md's
router-level summary isn't enough detail.

## Directory Layout

```
skills/<name>/
  SKILL.md            required
  scripts/             optional — executables run via the `shell` tool
  references/          optional — docs read on demand via agent_read_skill_file
  assets/               optional — templates, fixtures, sample data
```

`<name>` is the directory name by convention, but discovery keys skills by
the frontmatter `name` field, not the directory name — keep them identical
anyway so humans and the model see the same identifier.

`Skills._discover` (in `agent/skills.py`) walks `skills/` one level deep,
skips any directory without a `SKILL.md`, and skips (with a logged warning,
not a crash) any `SKILL.md` that fails to parse or is missing a required
field. A duplicate `name` across two skill directories is also skipped with
a warning — the second one loaded loses. Keep names unique.

## Frontmatter Fields

`SKILL.md` must start with a `---`-delimited YAML frontmatter block
(`_parse_skill_markdown` requires the file's first line to be `---` and
scans for a second `---` line to close it — an unterminated block is a
load error, not a partial parse).

| Field | Required | Type | Notes |
|---|---|---|---|
| `name` | yes | non-empty string | Must match `^[a-z0-9-]{1,64}$` by convention (enforced by this skill's `quick_validate.py`, not by the loader itself). Becomes the skill's key in `Skills.index()`. |
| `description` | yes | non-empty string | What the skill does and when to use it. This is the *only* text a model sees before deciding to activate the skill — see Progressive Disclosure below. Keep it to one or two sentences, budgeted to 300 chars by this skill's validator. |
| anything else | no | any YAML | The loader parses the whole frontmatter block into a dict but only reads `name` and `description`. Existing skills also carry `version` and `tags` for human/tooling use; the loader ignores them. Add fields freely — they cost nothing at runtime but are not currently surfaced anywhere. |

Everything after the closing `---` is the skill's **body** — plain Markdown,
no further structural requirements from the loader.

## Progressive Disclosure — Three Stages

The loader exists to keep unused skills cheap. Each stage costs more context
than the last, so the model (and you, writing the skill) should only pay for
what's needed:

1. **Index** (`Skills.index()`) — every skill's `name` + `description`, all
   the time, in every task. This is the only thing "always loaded." It must
   be enough for the model to decide *whether* to activate the skill without
   reading anything else — write the description for a reader who has never
   seen the rest of the file.
2. **Body** (`Skills.get_doc(name)`) — the full SKILL.md body plus the file
   manifest (see below), loaded only once the model activates the skill.
   This is where the workflow, tool/integration requirements, and routing to
   references live.
3. **Bundled files** (`Skills.read_file(name, relative_path)`, exposed to
   the model as the `agent_read_skill_file` tool) — one file at a time, only
   when the body's routing tells the model it needs that specific file. This
   is where `references/*.md` detail and `scripts/*` source belong, so a
   skill activation doesn't force-load content the current task doesn't
   need.

## The File Manifest

`Skills.get_doc(name)["files"]` is produced by `_skill_file_manifest`: it
recursively lists every regular file under `scripts/`, `references/`, and
`assets/` (any other top-level directory in the skill folder is invisible to
the loader), as sorted POSIX-style paths relative to the skill directory —
e.g. `scripts/init_skill.py`, `references/strangeclaw-skill-format.md`. This
is the list the model reads to know what it *can* fetch with
`agent_read_skill_file`; SKILL.md's body should reference these same paths
so the model knows what each file is *for*.

## Stage-3 Reads: `read_file` / `agent_read_skill_file`

`Skills.read_file(name, relative_path)` refuses absolute paths and any path
containing a `..` segment, then resolves the result and re-checks it stays
within the skill's own directory (`_is_within`) before reading — traversal
outside the skill folder is not possible even via symlink games on the
resolved path. Content longer than `max_file_chars` (constructor argument,
default 20000) is truncated with a trailing marker rather than returned in
full. A missing target file or non-UTF-8 content raises `SkillsError`,
surfaced to the model as a tool error rather than crashing the loop.

## No Permissions Rule

**Installing a skill grants no new access.** A skill is a Markdown document
plus optional inert files; it cannot enable a tool, an integration, or a
credential that isn't already configured on the agent. All a skill can do is
tell a model, which already has some fixed set of tools and integrations,
*how* to use them well for a given kind of task.

Concretely: if a skill's workflow depends on a specific tool or a named
integration, say so plainly — in the body, not just implied by example
payloads — so an operator wiring up the skill knows what to enable, and so
the model can report `unable — <tool/integration> not configured` instead of
silently failing or improvising a workaround.

Example `## Requirements` section for a skill that needs a tool and a
broker-mediated integration:

```markdown
## Requirements
- The `shell` tool, to run this skill's `scripts/*`.
- The `http_request` tool with `integration: "example-api"` configured in
  the host's integration policy. If `example-api` is not listed under
  `Configured integrations` in execution context, report inability instead
  of attempting the call.
```
