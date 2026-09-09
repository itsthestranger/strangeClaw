# Writing Repository Contents

Every write to `/repos/{owner}/{repo}/contents/{path}` requires the file's
current blob `sha` — GitHub uses it as an optimistic-concurrency check, and
a stale or missing `sha` returns `409` or `422` rather than silently
overwriting someone else's change. Always fetch-then-write, never write
blind.

## Step 1: Get The Current File SHA

`GET /repos/{owner}/{repo}/contents/{path}`

```json
{
  "method": "GET",
  "url": "https://api.github.com/repos/<owner>/<repo>/contents/<path>?ref=<branch>",
  "integration": "github",
  "headers": {},
  "body": null
}
```

Read `sha` from the JSON response. If the path does not exist yet, the
request 404s and there is no `sha` to pass — omit `sha` entirely from the
PUT body for a brand-new file (see below).

## Step 2a: Create Or Update A File

`PUT /repos/{owner}/{repo}/contents/{path}`

```json
{
  "method": "PUT",
  "url": "https://api.github.com/repos/<owner>/<repo>/contents/<path>",
  "integration": "github",
  "headers": {
    "Content-Type": "application/json"
  },
  "body": "{\"message\":\"Update config\",\"content\":\"<base64_encoded_file_bytes>\",\"sha\":\"<current_blob_sha>\",\"branch\":\"<branch>\"}"
}
```

- `content` is the full new file content, Base64-encoded — not a diff or
  patch.
- Omit `sha` when creating a file that does not exist yet; include it
  (the value from Step 1) when updating an existing file.
- `branch` defaults to the repository's default branch when omitted;
  always set it explicitly when the task names a branch.
- The `PUT` method is commented out by default in `secrets.example.yaml`
  and must be enabled for the `github` integration before this call can
  succeed — see the note in that file.

## Step 2b: Delete A File

`DELETE /repos/{owner}/{repo}/contents/{path}`

```json
{
  "method": "DELETE",
  "url": "https://api.github.com/repos/<owner>/<repo>/contents/<path>",
  "integration": "github",
  "headers": {
    "Content-Type": "application/json"
  },
  "body": "{\"message\":\"Remove obsolete config\",\"sha\":\"<current_blob_sha>\",\"branch\":\"<branch>\"}"
}
```

`DELETE` requests to this endpoint carry a JSON body (unusual for `DELETE`)
— `sha` is required, not optional, unlike the PUT case. Like `PUT`, the
`DELETE` method is commented out by default in `secrets.example.yaml`.

## Creating A Branch

Branches are refs, not a dedicated "create branch" endpoint. Get the SHA
you want to branch from, then create a new ref pointing at it.

`POST /repos/{owner}/{repo}/git/refs`

```json
{
  "method": "POST",
  "url": "https://api.github.com/repos/<owner>/<repo>/git/refs",
  "integration": "github",
  "headers": {
    "Content-Type": "application/json"
  },
  "body": "{\"ref\":\"refs/heads/<new_branch_name>\",\"sha\":\"<source_commit_sha>\"}"
}
```

`ref` must be the fully-qualified `refs/heads/<name>` form, not a bare
branch name. `sha` is a commit SHA (get it from
`GET /repos/{owner}/{repo}/git/refs/heads/{base_branch}` or from a known
commit) — see `references/git-data.md` for the full ref/commit/tree
sequence when the new branch also needs new content in the same operation.
A `422` here usually means the ref already exists or the SHA does not
resolve to a commit.
