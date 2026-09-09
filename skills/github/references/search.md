# Search

All GitHub search endpoints share one response shape:
`{"total_count", "incomplete_results", "items": [...]}`. `incomplete_results:
true` means GitHub's search index timed out before considering every match —
treat totals as a lower bound in that case, not an exact count.

## Search Code

`GET /search/code`

```json
{
  "method": "GET",
  "url": "https://api.github.com/search/code?q=retry+backoff+repo:<owner>/<repo>&per_page=30",
  "integration": "github",
  "headers": {},
  "body": null
}
```

Code search requires at least one qualifier beyond a bare term (e.g.
`repo:`, `org:`, `user:`, `filename:`, `extension:`, `path:`); a fully
unqualified query is rejected. Results omit file content — fetch it with
`GET /repos/{owner}/{repo}/contents/{path}` at the result's `sha`.

## Search Issues And Pull Requests

`GET /search/issues`

```json
{
  "method": "GET",
  "url": "https://api.github.com/search/issues?q=is:open+is:pr+repo:<owner>/<repo>+label:bug&sort=created&order=desc&per_page=50",
  "integration": "github",
  "headers": {},
  "body": null
}
```

Common qualifiers: `is:issue`/`is:pr`, `is:open`/`is:closed`, `author:`,
`assignee:`, `label:`, `milestone:`, `in:title`, `in:body`. `sort` accepts
`created`, `updated`, `comments`; omit `sort` to rank by best match.

## Search Repositories

`GET /search/repositories`

```json
{
  "method": "GET",
  "url": "https://api.github.com/search/repositories?q=org:<org>+language:python+topic:agents&sort=stars&order=desc",
  "integration": "github",
  "headers": {},
  "body": null
}
```

## Search Commits

`GET /search/commits`

```json
{
  "method": "GET",
  "url": "https://api.github.com/search/commits?q=repo:<owner>/<repo>+author:<username>+fix&sort=author-date&order=desc",
  "integration": "github",
  "headers": {},
  "body": null
}
```

## Query Syntax Notes

- Join qualifiers and free-text terms with `+` (URL-encoded space) inside
  the `q` parameter; do not JSON-encode the query — it is a single query
  string value, not a body.
- Qualifiers are `key:value` with no space around the colon; quote values
  containing spaces, e.g. `label:"needs triage"`.
- Search across all four endpoints is scoped to what the configured
  `github` token can see: public data plus any private repos it has
  access to.

## Rate Limits

Search endpoints have a **separate, much lower** rate limit than the rest
of the REST API — historically on the order of 30 requests/minute for an
authenticated token, versus thousands/hour for general REST calls. A `403`
with a `Retry-After` header or a rate-limit message in the body on a
`/search/*` call is very likely this secondary limit, not the general
one — wait for the interval named in `Retry-After` (or the reset time in
the `X-RateLimit-Reset` header) before retrying once, then report the
limitation rather than looping.
