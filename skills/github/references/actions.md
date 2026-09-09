# GitHub Actions: Runs, Jobs, Logs

## List Workflow Runs

`GET /repos/{owner}/{repo}/actions/runs`

```json
{
  "method": "GET",
  "url": "https://api.github.com/repos/<owner>/<repo>/actions/runs?branch=<branch>&status=completed&per_page=50",
  "integration": "github",
  "headers": {},
  "body": null
}
```

Useful filters: `branch`, `event`, `status` (`queued`, `in_progress`,
`completed`), `actor`, `created` (a date/range qualifier). Scope to a
specific workflow file with:

`GET /repos/{owner}/{repo}/actions/workflows/{workflow_id}/runs`

where `workflow_id` can be the numeric ID or the workflow filename (e.g.
`ci.yml`).

## Get One Workflow Run

`GET /repos/{owner}/{repo}/actions/runs/{run_id}`

```json
{
  "method": "GET",
  "url": "https://api.github.com/repos/<owner>/<repo>/actions/runs/<run_id>",
  "integration": "github",
  "headers": {},
  "body": null
}
```

Response includes `conclusion` (`success`, `failure`, `cancelled`,
`timed_out`, etc.), `status`, `head_sha`, and `run_started_at`.

## List Jobs For A Run

`GET /repos/{owner}/{repo}/actions/runs/{run_id}/jobs`

```json
{
  "method": "GET",
  "url": "https://api.github.com/repos/<owner>/<repo>/actions/runs/<run_id>/jobs?per_page=100",
  "integration": "github",
  "headers": {},
  "body": null
}
```

Each job entry includes its own `conclusion` and a `steps` array with
per-step `conclusion` and timing — this is the fastest way to identify
which step in a failing run actually failed before pulling logs.

## Re-Run A Workflow

`POST /repos/{owner}/{repo}/actions/runs/{run_id}/rerun`

```json
{
  "method": "POST",
  "url": "https://api.github.com/repos/<owner>/<repo>/actions/runs/<run_id>/rerun",
  "integration": "github",
  "headers": {},
  "body": null
}
```

Use `.../rerun-failed-jobs` instead of `.../rerun` to re-run only the jobs
that failed, leaving successful jobs untouched.

## Logs Are Binary Downloads — Not Yet Fetchable

`GET /repos/{owner}/{repo}/actions/runs/{run_id}/logs` and
`GET /repos/{owner}/{repo}/actions/jobs/{job_id}/logs` do not return JSON.
They return a `302` redirect to a time-limited signed URL that serves a
`zip` archive of plaintext log files. Likewise,
`GET /repos/{owner}/{repo}/actions/artifacts/{artifact_id}/zip` returns a
binary zip of build artifacts.

`http_request` decodes the response body as text and truncates it at a
fixed byte cap — it has no way to follow a redirect to a binary payload,
unzip it, or return binary content usefully. **Fetching workflow run logs
or artifacts is not possible with the current `http_request` tool.** This
needs a dedicated binary-download capability (tracked as a future backlog
item, K6.12) before this skill can support it. Until then:

- Use the jobs endpoint above (`.../jobs`) to get per-step
  `conclusion`/timing without needing full log text.
- If a task requires the actual log text, report inability plainly rather
  than attempting to fetch and misinterpret a truncated zip byte stream as
  text.
