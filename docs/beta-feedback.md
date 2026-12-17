---
title: "Beta Feedback & Bug Reporting — Channel Guide"
type: operations
domain: operations
doc_status: live
created: 2026-08-14
ownedBy: organisation-design-team
aboutSubjects: tortoise
aboutObjects: tortoise-beta
---

# Beta Feedback & Bug Reporting

Use the channels below to report bugs, ask questions, or share product feedback during the Tortoise beta.

| What you have | Where it goes |
|---|---|
| A bug or unexpected behavior | [File a bug report](https://github.com/daniel-ospina/tortoise/issues/new?template=bug_report.yml) — structured form that feeds directly into the issue tracker |
| A question, idea, or general feedback | [GitHub Discussions](https://github.com/daniel-ospina/tortoise/discussions) — threaded, async conversation |

## What to include in a bug report

The GitHub bug-report form walks through each field. If you share a bug in Discussions instead, include the same details:

```markdown
**Surface:** SDK / MCP server / CLI / REST API / hosted / self-hosted / embedded
**Expected:** what you expected to happen
**Actual:** what happened instead
**Graph JSON:** the payload you sent and the response you got
  (or `tortoise_graph_overview(section="structure")` output / a `tortoise backup --db <db-path>` export).
  Attach long JSON as a .json file rather than pasting inline.
**Steps:** minimal numbered repro, including the exact MCP tool call or CLI command
**Version:** `pip show tortoise-graph` version or the git SHA
**Mode:** hosted (streamable-http) / local HTTP / stdio / Docker / embedded
```

**Graph JSON helps most.** Most graph-engine bugs show up directly in the written point kinds, edges, or confidence outputs—attaching the JSON payload makes issues much faster to reproduce and fix.

## What happens after you file

1. Bug reports are automatically labeled `bug` and `beta-feedback`.
2. Reports are acknowledged within **2 business days** and either fixed directly, scoped into a tracked engineering task, or answered in-thread.
3. Discussion threads that turn into confirmed bugs are converted directly into tracked issues so nothing is lost.
4. Every report gets a reply in its thread when resolved.
