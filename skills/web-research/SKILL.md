---
name: web-research
description: Research a topic by formulating searches, evaluating results, and synthesizing well-sourced findings.
version: 1.0.0
tags: [research, web]
---

# Web Research

## When To Use
Use this skill when the task asks for current facts, market or product research, comparisons, background investigation, source-backed summaries, or claims that should be verified against web sources.

Do not use this skill for tasks that can be answered from local repository context alone. If the task concerns a stable concept and the user does not need sources, use normal reasoning unless web verification would materially improve accuracy.

## Must Browse When The Answer Is Temporally Unstable
If the answer can change over time, fetch a current source before answering. Prices, version numbers, release dates, API surfaces, office holders, schedules, standings, org charts, headcounts, laws, rates, and anything that happened after your training data are all temporally unstable. The `now` block in the prompt gives today's date; compare it against how recent your knowledge of the topic is, and browse when the gap could matter.

Answering an unstable question from memory is a failure even when the remembered answer turns out to be right. Say what you verified and when. If browsing is unavailable, state that the answer is from training data, give its likely vintage, and flag it as unverified.

## Research Workflow
1. Clarify the research objective in one sentence before searching.
2. Break broad topics into 2-4 focused search questions.
3. Use `web_search` with specific queries rather than one vague query. Send the independent ones together in a single `queries` call (see Multi-Query).
4. Inspect result titles, URLs, and snippets before choosing sources to fetch.
5. Use `web_fetch` on promising primary or high-quality secondary sources.
6. Compare evidence across multiple sources before drawing conclusions.
7. Iterate with narrower searches when sources disagree or gaps remain.
8. Synthesize the answer with clear caveats and source attribution.

## Search Strategy
Prefer queries that include concrete entities, dates, technical terms, or standards names. For recent topics, include the current year or a date constraint in the query when useful. For comparisons, search each side independently before searching for comparison articles.

Start broad enough to discover the vocabulary of the topic, then narrow. If search results are low quality, reformulate the query using terms found in better snippets or fetched pages.

## Multi-Query
Step 2 of the workflow gives you 2-4 focused questions. Searching them one per turn wastes three turns, because none of them depends on the others' answers. `web_search` takes them in one call:

- `query` — a single search string, up to 400 characters. Use it when the next search genuinely depends on what this one returns.
- `queries` — 1 to 4 search strings run in one call, each up to 400 characters. Duplicates are dropped. Use it for every set of searches you could have written down before seeing any results: the sides of a comparison, the facets of a topic, the same claim phrased for different vocabularies.
- `domains` — up to 10 hostnames (lower-case letters, digits, dots, hyphens; no scheme, path, port, or wildcard) that every query in the call is restricted to, e.g. `["docs.python.org", "peps.python.org"]`. Reach for it once you know which sites hold the answer; leave it off while you are still discovering the vocabulary.
- `recency_days` — 1 to 3650. Keeps only results from the last N days, across every query in the call. The engine rounds up to its nearest window (day, week, month, year), so past a year it filters nothing. Use it for the temporally unstable questions above, not for stable background.
- `max_results` — results per query, 1 up to the configured cap, which is also the default. Lower it when you are fanning out four queries and only want the top few from each.

A `queries` call answers with `groups`, one `{query, results}` entry per query in the order you asked, instead of a flat `results` list. If `partial` is true, a rate limit stopped the call early: the groups you got are complete, and only the queries missing from `groups` need re-running. A `query` call answers with the flat `results` list as before.

Reformulate one query at a time. Firing four rewordings of a question that already returned good results spends the rate limit without adding evidence.

## Source Evaluation
Prefer sources in this order:

- Primary sources: official documentation, standards bodies, government publications, company announcements, source repositories, original research papers, datasets.
- Specialist secondary sources: reputable technical blogs, industry publications, academic reviews, respected news outlets.
- General summaries: useful for orientation, but verify important claims elsewhere.

Treat SEO pages, anonymous reposts, generated-looking content, and unsupported claims as weak evidence. Do not rely on a single weak source for important conclusions.

## Fetching And Reading Sources
Use `web_fetch` for sources that appear directly relevant from search snippets. After fetching, extract the claims, dates, numbers, and named entities that answer the research question. If fetched content is thin, paywalled, unrelated, or mostly boilerplate, discard it and fetch a better source.

When a source mentions another primary source, search for or fetch the primary source before relying on the claim.

## Reading Pages
`web_fetch` reads a page in the sandbox and returns a window of it, not the whole thing. Work it in this order:

1. Fetch with the default `extract: "text"`. It strips the markup and returns readable text. Never dump raw HTML into your context — `extract: "raw"` is for the rare case where you need the markup itself (a meta tag, an embedded JSON blob).
2. Use `extract: "markdown"` when link targets matter: it keeps each link's URL, so you can follow references without guessing at them.
3. If `has_more` is true, the page continues past what you were given. To jump to the part you care about, re-fetch the same URL with `find: "<literal phrase>"`; you get up to 10 windows of surrounding text, each with a `char_offset`.
4. To read on from a point, re-fetch with `offset` set to that `char_offset`, or to the previous response's `offset + chars_returned` to continue in order. `max_chars` sets how much comes back.

Re-reading a URL you already fetched costs nothing — the page is cached for the task — so page deliberately rather than asking for one enormous window. Read only as far as the question needs.

## Citing Sources
- Link the exact page that supports the claim: the specific document, section, or anchor you actually read, not the site's homepage.
- Put the citation next to the claim it supports, not in a pile at the end. A reader should never have to guess which source backs which sentence.
- Never cite a bare search URL or a search results page. Search is how you found the source; the source is what you cite.
- Cite what the page says, not what you inferred from it. When a conclusion is yours rather than the source's, mark it as an inference and name the evidence it rests on.
- Include the source's date when the claim is time-sensitive.

## Handling Conflicts And Gaps
If sources disagree, report the disagreement instead of hiding it. Prefer the more primary, more recent, and more specific source when there is a clear quality difference. If the evidence remains insufficient, say what is missing and what conclusion is still uncertain.

## Synthesis Format
For most research tasks, structure the final answer as:

- Direct answer or executive summary.
- Key findings with source-backed evidence.
- Important caveats, uncertainty, or disagreements.
- Source list or inline source attribution, depending on the user's requested format.

Keep the synthesis proportional to the task. Do not dump raw search results. Explain what the evidence supports and what it does not support.
