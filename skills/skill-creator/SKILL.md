---
name: skill-creator
description: Scaffold, write, and validate a new strangeClaw Agent Skill — frontmatter, body, and any bundled scripts/references/assets — before it's committed under skills/.
version: 1.0.0
tags: [meta, skills, authoring]
---

# Skill Creator

## When To Use
Use this skill when asked to create, draft, restructure, or validate a
strangeClaw Agent Skill: a new `skills/<name>/SKILL.md`, or a change to an
existing one's frontmatter, body, or bundled `scripts/`, `references/`, or
`assets/` files. Not for using an existing skill's own workflow — read that
skill instead.

## Principles
strangeClaw's model is capable; a skill is not a script for a weak model to
follow blindly. Write it to a peer who needs the *domain-specific* knowledge
it can't infer — house conventions, exact request shapes, gotchas — not
step-by-step hand-holding for things the model already knows how to do.

- **Preserve intent and scope.** A skill should do one coherent thing. Don't
  fold unrelated workflows into one file because they touched the same task;
  don't split one workflow across skills because a section got long — use
  `references/` for that instead (see Reference Table below).
- **Specificity proportional to risk.** Spell out exact steps for
  destructive, hard-to-reverse, or easy-to-get-subtly-wrong operations
  (auth headers, migration order, force flags). Leave low-risk judgment
  calls to the model's own reasoning — don't over-specify things that don't
  need it.
- **Cheap discovery.** Only `name` + `description` are loaded for every
  task, for every skill, always. If the description doesn't tell the model
  *when* to activate the skill in one or two sentences, the skill is
  effectively invisible — see `references/strangeclaw-skill-format.md` for
  the exact field contract.
- **Progressive disclosure, three stages.** Index (name+description, always)
  → body (`SKILL.md` content + file manifest, on activation) → bundled files
  (one at a time via `agent_read_skill_file`, on demand). Put workflow and
  routing in the body; put long detail, per-case reference tables, and
  script source in `references/` and `scripts/` so activation stays cheap.
- **Skills grant no access.** A skill cannot enable a tool, integration, or
  credential. It can only tell a model how to use what's already configured.
  Every skill whose workflow depends on a specific tool or integration must
  say so in a `## Requirements` section — see the example in
  `references/strangeclaw-skill-format.md`.

## Workflow
1. **Init** — run `scripts/init_skill.py <name> --path skills --resources
   <comma-list>` to scaffold `skills/<name>/SKILL.md` plus any of
   `scripts/`, `references/`, `assets/` the skill needs. Refuses invalid
   names (`^[a-z0-9-]{1,64}$`) and refuses to overwrite an existing
   directory.
2. **Write** — replace the scaffolded placeholders: a description that
   makes the index entry actionable on its own, then a body with a `## When
   To Use` section, a `## Requirements` section if any tool/integration is
   needed, and a workflow. Move long or rarely-needed detail into
   `references/*.md` and route to it from the body; keep the body itself
   under about 150 lines.
3. **Validate** — run `scripts/quick_validate.py skills/<name>` after every
   edit. It checks the frontmatter parses the way `agent/skills.py` parses
   it, the name regex, the description length, that no leftover
   still-to-do marker was left in the file, and that every
   `scripts/`/`references/`/`assets/` path the body mentions actually
   exists.
4. **Test-load** — construct `Skills("skills")` (see
   `tests/test_builtin_skills.py` for the pattern) and confirm the new
   skill appears in `.index()`, that `.get_doc(name)["files"]` lists the
   bundled files you expect, and that `.read_file(name, path)` returns each
   one. This is the same path the running agent uses; a skill that only
   "looks right" in an editor can still fail to parse.

## Reference Table

| Read `references/strangeclaw-skill-format.md` when... |
|---|
| You need the exact frontmatter contract (which fields are required, what the loader does with the rest). |
| You need to explain the three-stage disclosure model precisely, not just by name. |
| You need to know exactly what the file manifest includes and how `read_file`/`agent_read_skill_file` traversal protection works. |
| You're writing a `## Requirements` section and want the worked example. |

For everything else — description wording, workflow shape, how much to put
in `references/` versus the body — this file is the whole skill; you don't
need to activate anything further.
