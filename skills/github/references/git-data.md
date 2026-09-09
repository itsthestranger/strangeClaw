# Git Data API: Multi-File Commits

The Contents API (`references/contents-write.md`) writes one file per
request and one commit per file. To land several file changes in a single
commit, use the lower-level Git Data API instead: blobs, trees, commits,
and refs, composed in sequence.

## The Sequence

1. Resolve the branch's current commit SHA (the parent for the new
   commit) and its tree SHA (the base for the new tree).
2. Create one blob per changed file.
3. Create one new tree that layers those blobs onto the base tree.
4. Create one new commit pointing at the new tree and the parent commit.
5. Move the branch ref to the new commit.

### Step 1: Resolve The Branch Head

`GET /repos/{owner}/{repo}/git/refs/heads/{branch}`

```json
{
  "method": "GET",
  "url": "https://api.github.com/repos/<owner>/<repo>/git/refs/heads/<branch>",
  "integration": "github",
  "headers": {},
  "body": null
}
```

Take `object.sha` as `<parent_commit_sha>`. Then fetch that commit to get
its tree:

`GET /repos/{owner}/{repo}/git/commits/{parent_commit_sha}`

```json
{
  "method": "GET",
  "url": "https://api.github.com/repos/<owner>/<repo>/git/commits/<parent_commit_sha>",
  "integration": "github",
  "headers": {},
  "body": null
}
```

Take `tree.sha` as `<base_tree_sha>`.

### Step 2: Create A Blob Per File

`POST /repos/{owner}/{repo}/git/blobs`

```json
{
  "method": "POST",
  "url": "https://api.github.com/repos/<owner>/<repo>/git/blobs",
  "integration": "github",
  "headers": {
    "Content-Type": "application/json"
  },
  "body": "{\"content\":\"<base64_encoded_file_bytes>\",\"encoding\":\"base64\"}"
}
```

Repeat once per changed file; collect each response's `sha`. For a plain
UTF-8 text file you can send `\"encoding\":\"utf-8\"` with raw text in
`content` instead of Base64, but Base64 is safer for anything that might
contain characters JSON string-escaping mishandles.

### Step 3: Create A New Tree

`POST /repos/{owner}/{repo}/git/trees`

```json
{
  "method": "POST",
  "url": "https://api.github.com/repos/<owner>/<repo>/git/trees",
  "integration": "github",
  "headers": {
    "Content-Type": "application/json"
  },
  "body": "{\"base_tree\":\"<base_tree_sha>\",\"tree\":[{\"path\":\"agent/tools.py\",\"mode\":\"100644\",\"type\":\"blob\",\"sha\":\"<blob_sha_1>\"},{\"path\":\"docs/example.md\",\"mode\":\"100644\",\"type\":\"blob\",\"sha\":\"<blob_sha_2>\"}]}"
}
```

`base_tree` carries forward every unchanged file automatically — only list
entries for files you added, modified, or deleted. To delete a file in
this tree, omit its `sha` and set `\"sha\":null`. `mode` is `100644` for a
normal file, `100755` for an executable file, `120000` for a symlink.

### Step 4: Create The Commit

`POST /repos/{owner}/{repo}/git/commits`

```json
{
  "method": "POST",
  "url": "https://api.github.com/repos/<owner>/<repo>/git/commits",
  "integration": "github",
  "headers": {
    "Content-Type": "application/json"
  },
  "body": "{\"message\":\"Update tools and docs together\",\"tree\":\"<new_tree_sha>\",\"parents\":[\"<parent_commit_sha>\"]}"
}
```

`parents` is an array — a normal commit has exactly one entry; a merge
commit would have two or more, but that is out of scope for an agent-driven
edit.

### Step 5: Move The Branch Ref

`PATCH /repos/{owner}/{repo}/git/refs/{ref}`

```json
{
  "method": "PATCH",
  "url": "https://api.github.com/repos/<owner>/<repo>/git/refs/heads/<branch>",
  "integration": "github",
  "headers": {
    "Content-Type": "application/json"
  },
  "body": "{\"sha\":\"<new_commit_sha>\",\"force\":false}"
}
```

`ref` in the URL omits the leading `refs/` (unlike `git/refs` creation,
which needs the fully-qualified `refs/heads/<name>` — see
`references/contents-write.md`). Leave `force: false` unless the task
explicitly calls for a non-fast-forward rewrite of the branch; a `422`
here usually means the branch moved concurrently and `parents` is now
stale — re-run from Step 1.
