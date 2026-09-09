# Pull Requests And Reviews

All examples are the `args` payload for `http_request` with
`integration: "github"`. `body` is a JSON-encoded string, never a nested
object; use `body: null` for `GET`.

## Create A Pull Request

`POST /repos/{owner}/{repo}/pulls`

```json
{
  "method": "POST",
  "url": "https://api.github.com/repos/<owner>/<repo>/pulls",
  "integration": "github",
  "headers": {
    "Content-Type": "application/json"
  },
  "body": "{\"title\":\"Fix retry backoff\",\"head\":\"fix-retry-backoff\",\"base\":\"main\",\"body\":\"Description...\",\"draft\":false}"
}
```

`head` can be `owner:branch` for a fork PR. Set `draft: true` to open as a
draft — this is the only REST-level control over draft state (see
"Toggling Draft Status" below for changing it after creation).

## List Pull Requests

`GET /repos/{owner}/{repo}/pulls`

```json
{
  "method": "GET",
  "url": "https://api.github.com/repos/<owner>/<repo>/pulls?state=open&per_page=100",
  "integration": "github",
  "headers": {},
  "body": null
}
```

## List Files Changed In A Pull Request

`GET /repos/{owner}/{repo}/pulls/{pull_number}/files`

```json
{
  "method": "GET",
  "url": "https://api.github.com/repos/<owner>/<repo>/pulls/<pull_number>/files?per_page=100",
  "integration": "github",
  "headers": {},
  "body": null
}
```

Paginate with `page` following the `Link` header; a very large diff can span
many pages and each file's `patch` field is itself truncated by GitHub for
huge files.

## Create A Review (Batch Comments + Verdict)

`POST /repos/{owner}/{repo}/pulls/{pull_number}/reviews`

```json
{
  "method": "POST",
  "url": "https://api.github.com/repos/<owner>/<repo>/pulls/<pull_number>/reviews",
  "integration": "github",
  "headers": {
    "Content-Type": "application/json"
  },
  "body": "{\"event\":\"COMMENT\",\"body\":\"Overall summary...\",\"comments\":[{\"path\":\"agent/tools.py\",\"line\":42,\"side\":\"RIGHT\",\"body\":\"Consider a guard clause here.\"}]}"
}
```

`event` is one of `APPROVE`, `REQUEST_CHANGES`, or `COMMENT`.

## Create A Single Review Comment On A Line

`POST /repos/{owner}/{repo}/pulls/{pull_number}/comments`

```json
{
  "method": "POST",
  "url": "https://api.github.com/repos/<owner>/<repo>/pulls/<pull_number>/comments",
  "integration": "github",
  "headers": {
    "Content-Type": "application/json"
  },
  "body": "{\"commit_id\":\"<head_sha>\",\"path\":\"agent/tools.py\",\"line\":42,\"side\":\"RIGHT\",\"body\":\"Consider a guard clause here.\"}"
}
```

## The `position` vs `line` Trap

Two different, incompatible ways to address a diff line exist on these
endpoints:

- `position`: a 1-based offset **into the unified diff hunk itself**, not a
  file line number. It is the legacy field, still accepted, but it shifts
  whenever the diff is regenerated (a rebase, a force-push, even an
  unrelated line changing above it) — a comment anchored by `position` can
  silently land on the wrong line or fail to attach at all on a later push.
- `line` (+ optional `start_line` for a multi-line range): the actual
  **file line number**, stable across diff regeneration as long as the file
  content at that line hasn't moved.

Prefer `line`/`start_line` over `position` for anything written by an
agent. `line` requires `side`:

- `side: "RIGHT"` — the new (post-change) version of the file; use this for
  almost all comments on added or unchanged lines.
- `side: "LEFT"` — the old (pre-change) version; use this only when
  commenting on a line that was deleted or on the "before" half of a
  multi-line range that spans the diff boundary.

Omitting `side` when using `line` is rejected by the API on many payload
shapes — always set it explicitly.

## Toggling Draft Status On An Existing Pull Request

REST has no endpoint to flip `draft` on a PR that already exists (only
`POST .../pulls` accepts `draft` at creation time). Use the GraphQL API
instead:

`POST /graphql` (note: this is a different path than every other endpoint
in this skill — no `/repos/...` prefix, GraphQL lives directly under the
API root).

```json
{
  "method": "POST",
  "url": "https://api.github.com/graphql",
  "integration": "github",
  "headers": {
    "Content-Type": "application/json"
  },
  "body": "{\"query\":\"mutation($id:ID!){markPullRequestReadyForReview(input:{pullRequestId:$id}){pullRequest{isDraft}}}\",\"variables\":{\"id\":\"<pull_request_node_id>\"}}"
}
```

Use `convertPullRequestToDraft` (same shape) to go the other direction.
`pull_request_node_id` is the REST response's `node_id` field, not the
numeric `id` or `number`.

## Auto-Merge

REST has no auto-merge toggle either; use the GraphQL mutation
`enablePullRequestAutoMerge`:

```json
{
  "method": "POST",
  "url": "https://api.github.com/graphql",
  "integration": "github",
  "headers": {
    "Content-Type": "application/json"
  },
  "body": "{\"query\":\"mutation($id:ID!,$method:PullRequestMergeMethod!){enablePullRequestAutoMerge(input:{pullRequestId:$id,mergeMethod:$method}){pullRequest{autoMergeRequest{enabledAt}}}}\",\"variables\":{\"id\":\"<pull_request_node_id>\",\"method\":\"SQUASH\"}}"
}
```

`mergeMethod` is one of `MERGE`, `SQUASH`, `REBASE`. Auto-merge only takes
effect once required status checks and reviews pass, and only if the
repository has auto-merge enabled in its settings — a `policy_denied` or a
GraphQL `errors` array with a permission message means one of those
preconditions isn't met, not that the request shape is wrong.
