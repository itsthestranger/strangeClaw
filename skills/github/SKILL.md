---
name: github
description: Work with the GitHub REST API using configured auth, issues, pull requests, and repository contents.
version: 1.0.0
tags: [api, github, repository]
---

# GitHub API

## When To Use
Use this skill when a task requires interacting with the GitHub REST (or,
for a few gaps in REST, GraphQL) API: creating issues, listing or reviewing
pull requests, reading or writing repository contents, inspecting Actions
runs, searching, or diagnosing GitHub API errors.

## Requirements
- The `http_request` tool with `integration: "github"` configured. If
  `github` is not listed under `Configured integrations` in execution
  context, report inability with the broker reason instead of attempting
  the call.
- Never set `Authorization` or other protected auth headers directly;
  credentials are injected by the host-side broker. Never ask the user to
  paste raw API tokens into task text.

## Workflow
1. Identify the GitHub owner, repository, and operation; ask for missing
   owner/repo/path/branch details before calling the API.
2. Use `http_request` with `integration: "github"` for private repositories,
   writes, and authenticated reads. Base URL is `https://api.github.com`.
3. Consult the reference table below for the exact request shape once you
   know which kind of operation this is.
4. Follow pagination (`per_page`/`page`, the `Link` header) only until the
   requested data is complete.
5. Inspect status codes, response body `message`, and `documentation_url`
   fields on errors (see Errors below).
6. If broker returns `policy_denied`, include `requested_method`,
   `requested_url`, and `reason` in your report and do not retry the same
   denied request. If it returns `rate_limited`, wait and retry once, or
   report the limitation when waiting is not appropriate.
7. Summarize created issues, pull request lists, review outcomes, or file
   content findings.

## Reference Table

| Read `references/...` when... |
|---|
| `pulls-and-reviews.md` — creating/listing PRs, listing PR files, posting reviews or line comments, choosing `line`/`side` vs the legacy `position` field, toggling draft status, or enabling auto-merge. |
| `contents-write.md` — reading a file's SHA before a write, creating/updating/deleting one file via the Contents API, or creating a new branch. |
| `actions.md` — listing/inspecting workflow runs and jobs, re-running a workflow, or you were about to fetch logs/artifacts (read this first — that's not supported yet). |
| `search.md` — searching code, issues/PRs, repositories, or commits, including query-syntax qualifiers and the separate search rate limit. |
| `git-data.md` — committing changes to more than one file at once (blobs → tree → commit → ref), lower-level than the Contents API. |

## Core Endpoint Patterns

Create an issue (`POST /repos/{owner}/{repo}/issues`):

```json
{
  "method": "POST",
  "url": "https://api.github.com/repos/<owner>/<repo>/issues",
  "integration": "github",
  "headers": {
    "Content-Type": "application/json"
  },
  "body": "{\"title\":\"Bug report\",\"body\":\"Steps to reproduce...\"}"
}
```

Optional issue fields include `assignees`, `labels`, and `milestone` when the
user provides or asks for them.

List pull requests (`GET /repos/{owner}/{repo}/pulls`) — see
`references/pulls-and-reviews.md` for creating, reviewing, and merging one:

```json
{
  "method": "GET",
  "url": "https://api.github.com/repos/<owner>/<repo>/pulls?state=open&per_page=100",
  "integration": "github",
  "headers": {},
  "body": null
}
```

Read repository contents (`GET /repos/{owner}/{repo}/contents/{path}`, omit
`{path}` to list the root) — see `references/contents-write.md` for writing
or deleting a file:

```json
{
  "method": "GET",
  "url": "https://api.github.com/repos/<owner>/<repo>/contents/<path>?ref=<branch_or_sha>",
  "integration": "github",
  "headers": {},
  "body": null
}
```

File response shape can be metadata JSON (with Base64 `content`) or raw text
depending on accepted media type. Decode Base64 before reasoning over text.

## Pagination

GitHub REST list endpoints commonly use `per_page` and `page`, and may
include a `Link` response header with `rel="next"`. Continue pagination only
until the requested information is complete; call the `Link` next URL
directly with the same integration.

## Errors

- 400: malformed query or payload. 401: integration credential invalid or
  missing. 403: insufficient permission, or a rate limit (see
  `references/search.md` for the search-specific limit). 404: resource
  missing or token lacks private-repo access. 409: merge/state conflict.
  422: validation failed (often duplicate data or a stale SHA/ref). 429:
  rate limited; retry once with wait or report the limitation.

Report GitHub's `message` field and any `documentation_url`, but never echo
credentials.
