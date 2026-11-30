---
title: "#14897 — the MCP's lifecycle tier per harness: what we write, what each harness reads, and what makes the tools present at session start"
type: evidence
domain: product
doc_status: live
created: 2026-11-24
ownedBy: epistemic-team
aboutSubjects: epistemic-team
aboutObjects: tortoise
---

# #14897 — the MCP's lifecycle tier per harness

Phase 0 (sourced matrix) and Phase 0b (assumptions tested) of **#14897**, plus the
one code change the measurement justified. Every row says what it measured and
where; a row that could not be sourced is **UNKNOWN**, not filled in.

**Measured at** `9ad9ef32c1` (the commit the fix was applied to), on a linux/amd64
cloud cell.

---

## 1 · The defect, measured rather than described

The issue's claim was that our own box had `lazy: true` on the Tortoise entry, so
26 working tools sat behind a manual `mcp_load`. **Re-measured, and the merge
reproduces — with one correction to the causal story.** The installer did NOT
write `lazy`. It wrote an entry that *omitted* the field, and the layer below
supplied it.

⛔ **WHICH LOADER PERFORMS THAT MERGE IS A SEPARATE QUESTION, AND THIS BOX DOES
NOT ANSWER IT IN THE OBVIOUS WAY.** The reproduction below is
`mcp_selfcheck.read_entry`, i.e. **our verifier's model** of the merge — and the
model is right for the copy that implements `mergeMcpLayers`
(`$AGENT_INFRA_PATH/extensions/mcp-client/index.ts`). The copy this box actually
executes (`~/.pi/agent/extensions/…`, identified by its log line below) resolves ONE file first-found-wins and
never consults the base, so under *that* loader an entry omitting `lazy` is eager
and nothing is inherited. **The fix is correct under both** (§4), and that is why
it writes the field instead of relying on inheritance. What is NOT claimed here is
that the pre-fix observable state was produced by that inheritance on this box —
the state was measured through the verifier, and which loader produced the
original `[lazy, sleeping]` is not established by this pass.

```text
$ python -c '… mcp_selfcheck.read_entry("pi", project_dir=Path("."))'   # the MERGED model
source: /home/cmux/tortoise/.worktrees/tm-14897/.mcp.json
files read: ['<repo>/.mcp.json', '/home/cmux/.pi/agent/.mcp.json']
merged keys: ['_comment','_origin','args','command','cost','env',
              'idleTimeoutMs','lazy','purpose','timeoutMs','type','whenToLoad']
lazy = True   idleTimeoutMs = 900000
```

Every tier field in that merged view — `lazy`, `idleTimeoutMs`, `timeoutMs`,
`purpose`, `whenToLoad`, `cost` — comes from `~/.pi/agent/.mcp.json`, **not** from
the entry `tortoise onboard` wrote. And the same module's live probe (which
proves the ENDPOINT, not the loader) returned:

```text
$ tortoise mcp-status --live
Tortoise MCP: OK … live call succeeded — 26 tools registered
```

Both statements were true at once. That is the defect: the verdict grades the
**endpoint**, and the promise is **the tools in the session**. Three files carry
the mechanism:

| # | file:line | what it says |
|---|---|---|
| 1 | `tortoise/harness_onboard.py:139` (`bridge_entry`) | wrote `type`/`command`/`args`/`env`/`_comment` — **no `lazy`** |
| 2 | `$AGENT_INFRA_PATH/extensions/mcp-client/index.ts:806` (`mergeMcpLayers`) | repo wins *each field it SETS*, inherits *each field it OMITS*; `lazy` is in neither `HTTP_TRANSPORT_FIELDS` (:617) nor `STDIO_TRANSPORT_FIELDS` (:621), so nothing ever deletes it |
| 3 | `tortoise/mcp_selfcheck.py` (`read_entry`) | merged base+repo *correctly*, then no code ever **read** `lazy` |

An omission is not "eager". It is "whatever the layer below says".

⛔ **THIS PASSAGE HAS BEEN WRONG IN FOUR DIFFERENT WAYS, SO IT NOW CARRIES ONE
MEASURED ACCOUNT AND THE METHOD FAILURE THAT PRODUCED THE OTHERS.** Earlier notes
here argued (in turn) that the deployed copy merges, that it does not, that the two
copies are byte-identical, and that a log string decides which one runs. Measured
on 2026-11-30 at 11:05–11:40 UTC on `cmux`, at the path the argument is about:

```text
$ stat -c '%n size=%s mtime=%y' ~/.pi/agent/extensions/mcp-client/index.ts
/home/cmux/.pi/agent/extensions/mcp-client/index.ts size=108121 mtime=2026-11-17 01:36:44
$ wc -l ~/.pi/agent/extensions/mcp-client/index.ts            # DEPLOYED
2192
$ md5sum ~/.pi/agent/extensions/mcp-client/index.ts /home/cmux/agent-infra/extensions/mcp-client/index.ts
e817c5a8d06702734ff6b1b5a899f805  /home/cmux/.pi/agent/extensions/mcp-client/index.ts
e817c5a8d06702734ff6b1b5a899f805  /home/cmux/agent-infra/extensions/mcp-client/index.ts
$ grep -c 'mergeMcpLayers' ~/.pi/agent/extensions/mcp-client/index.ts
16
```

| path | size · lines · md5 | mtime | `mergeMcpLayers` |
|---|---|---|---|
| `~/.pi/agent/extensions/mcp-client/index.ts` (the deployed copy) | 108,121 B · 2,192 · `e817c5a8…` | 2026-11-17 01:36:44 | `:806` (16 refs) |
| `$AGENT_INFRA_PATH/extensions/mcp-client/index.ts` (the source) | 108,121 B · 2,192 · `e817c5a8…` | — | `:806` (16 refs) |

Both files are the **same bytes**, so on this box the deployed copy IS the merging
loader. Its real line numbers, each read out of the file:

```text
$ sed -n '617p;621p;806p;1218p;1364p;1682p;1938p;2168p' <deployed>
617:  const HTTP_TRANSPORT_FIELDS = ["url", "headers", "oauth"] as const;
621:  const STDIO_TRANSPORT_FIELDS = ["command", "args", "env", "cwd"] as const;
806:  export function mergeMcpLayers(
1218: export function resolveMcpJsonPath(startDir: string = process.cwd()): string | null {
1364:    if (cfg.lazy === true && !forcedEager) lazySkipped.push(name);
1682:       lazy: config.lazy === true,
1938:       const lazy = cfg.lazy === true;
2168:         `searched up from ${searchedDir})`
```

⛔ **THE METHOD FAILURE, named so it is not repeated.** Two claims above were built
on refs that do not exist in this file: `cfg.lazy === true` was cited at `:681`,
`:873`, `:1125` — those are three *comments* (an SSE note, a merge `continue` note,
a `timeoutMs` note) — and `resolveMcpJsonPath` at `:580`. Those are the line
numbers of a **different, older file** that sits on this same box:

```text
$ stat -c '%n size=%s mtime=%y' /home/cmux/orchestrator/state/wt-stallfix/extensions/mcp-client/index.ts
/home/cmux/orchestrator/state/wt-stallfix/extensions/mcp-client/index.ts size=54537 mtime=2026-11-04 04:56:58
$ wc -l  …  1376        $ md5sum …  24b31d70e26bb7f789531d3987dc3a87
$ grep -c 'mergeMcpLayers' …   0
$ grep -n '^export function resolveMcpJsonPath\|cfg.lazy === true' …
580:  export function resolveMcpJsonPath(startDir: string = process.cwd()): string | null {
681:     if (cfg.lazy === true && !forcedEager) lazySkipped.push(name);
1125:      const lazy = cfg.lazy === true;
```

That is an abandoned **worktree** copy from 2026-11-04 — not `~/.pi/agent/extensions`,
which was replaced on 2026-11-17, two weeks before any of these notes were written.
A search result with the right basename was promoted to "the deployed copy" without
printing the path or its mtime, and the `:580`/`:681`/`:1125` refs came with it.

⛔ **And the log-string discriminator was not a discriminator.** A note here quoted
`[mcp-client] Resolved .mcp.json: … incl. ~/.pi/agent fallback` as the deployed
copy's wording, attributing it to `:1352`. Both halves are false on this box:
`:1352` is a comment ("THE BELT FOR A DIRECT CALLER"), the real log lines are
`:2168`/`:2172` and read `searched up from ${searchedDir})`, and

```text
$ rg -n 'incl\. ~/\.pi/agent fallback' <deployed> <source>
(no match in either copy — exit 1)
```

so that string cannot distinguish the two files, because neither contains it.

**Consequence for §1:** on this box the deployed loader **does** merge, which is
§1's inheritance story, and the original `tortoise [lazy, sleeping]` catalogue line
is that merge observed at runtime. `mcp_selfcheck.read_entry` models the same merge
(`reversed(layers[:-1])`, project layer applied last), which is why the verifier
reproduced the defect. Nothing in the fix depends on settling which build a given
process loaded: **a declared `"lazy": false` is eager under the merging loader (it
wins the field) and is the only value there is under a first-found-wins one**, which
is why the entry declares it instead of relying on inheritance.

⛔ **The residual to carry forward:** a citation of a line number is a claim about
ONE deployment, and stale worktree copies of `extensions/mcp-client/` exist on a
busy box. Before concluding anything about inheritance, print the **path**, its
**mtime** and its **hash** — `find … -name index.ts -printf '%s %TY-%Tm-%Td %p\n'`
— and remember that the files on disk are not proof of the build a running process
loaded. This document is evidence for the *mechanism*, never for a particular box's
build.

---

## 2 · The matrix

The harness list is the CLI's own (`tortoise onboard --harness`): `claude`,
`claude-code`, `pi`, `codex`, `cursor` (`tortoise/__main__.py:18761` — the
`choices=[…]` of the `onboard` group's `--harness`).

| harness | config we write · source | format | eager / lazy mechanism | instruction surface we write | hook seam (`CAPTURE_SEAM`) | verified |
|---|---|---|---|---|---|---|
| **pi** | `.mcp.json` (project) · `~/.pi/agent/.mcp.json` (user) — `mcp_selfcheck.HARNESS_CONFIG_PATHS:136` | JSON, `mcpServers.<name>` | **TIER EXISTS**: `mcp-client` reads `cfg.lazy === true` — `~/.pi/agent/extensions/mcp-client/index.ts:1364` (also `:1682`, `:1938`), which on this box is byte-identical to `$AGENT_INFRA_PATH/extensions/mcp-client/index.ts` (§1 carries the measurement). Absent/false ⇒ connected at startup. ⛔ pi's **built-in** loader is a *different* file set (`.pi/mcp.json`, `~/.pi/agent/mcp.json`, keys `enabled`/`exposure`/`toolExposure`) — external doc: `@earendil-works/pi-coding-agent/docs/mcp.md` §"Configure servers" | `AGENTS.md` (`INSTRUCTION_FILES`) | `tortoise/pi-hooks/tortoise-capture.ts` | file:line **and** the harness's own shipped docs |
| **claude** / **claude-code** | `.mcp.json` (project) · `~/.claude.json` · `~/.claude/settings.json` — `HARNESS_CONFIG_PATHS:139-140` | JSON, `type: "http"` required for a url entry | **no documented tier** — servers are registered/connected by the client; UNKNOWN whether any deferred-load exists. External: `code.claude.com/docs/en/mcp-servers`, `/mcp-quickstart`, `/settings-reference` | `CLAUDE.md` — **still current**: `code.claude.com/docs/en/debug-your-config`, `/best-practices` ("loaded into every session") | `tortoise/claude-hooks/session-end.sh` (+ per-turn hook) | external docs only (no local install to read) |
| **cursor** | `.cursor/mcp.json` (project) · `~/.cursor/mcp.json` (user) — `HARNESS_CONFIG_PATHS:144` | JSON; stdio entries need `type: "stdio"`, remote entries must not carry it (`__main__._harness_mcp_config`) | **no documented tier** — UNKNOWN | `AGENTS.md` (ours) — Cursor *also* reads `.cursor/rules/*.mdc`, which take precedence over `AGENTS.md` (external, secondary sources; not corroborated by Cursor's own docs in this pass) | `tortoise/cursor-hooks/session-end.sh` | config path: our code; instruction precedence: **secondary sources only** |
| **codex** | TOML only: `~/.codex/config.toml` — the installer **refuses** and prints a `[mcp_servers.tortoise]` table to paste (`write_config`, `_TOML_HARNESSES`) | TOML, `[mcp_servers.<name>]` | **no documented tier** — UNKNOWN. External: `learn.chatgpt.com/docs/config-file/config-advanced` (nested `mcp_servers.<n>.enabled`), `shipyard.build` cheat-sheet | `AGENTS.md` (external: `symposium.dev`, `shipyard.build`, `learn.chatgpt.com` all describe `AGENTS.md` discovery) | `tortoise/codex-hooks/session-end.sh` | external docs only |

**A cell that could not be sourced is UNKNOWN.** No harness besides `pi` documents a
startup-vs-on-demand tier, so #14897's "lazy by default" is a **pi-and-this-extension**
fact, not a property of the five.

---

## 3 · The six assumptions of Phase 0b

| # | assumption | verdict | evidence |
|---|---|---|---|
| 1 | "`CLAUDE.md` is the instruction file for Claude Code" | **CONFIRMED** (still true, 2026) | `code.claude.com/docs/en/debug-your-config`, `/best-practices`. Cursor: `.cursor/rules/*.mdc` **and** `AGENTS.md` — so a top-level file alone is the weaker surface there |
| 2 | "`AGENTS.md` is the cross-harness convention" | **PARTIALLY FALSIFIED** | pi/codex: yes. Cursor: yes but subordinate to `.cursor/rules`. Claude Code: **no** — `CLAUDE.md` |
| 3 | "Registering an MCP server in a config file is the right mechanism" | **CONFIRMED, with a caveat** | all four supported-by-doc harnesses document a config file and a `mcp add` CLI that writes it; plugins exist but are not required. Caveat: for **pi** the file we write is a third-party extension's convention (§5.1) |
| 4 | "Eager loading is the goal" | **FALSIFIED as the goal; CONFIRMED as the default** | hooks (recall before the model sees the prompt) are what makes it *awesome*; eager is only the floor. The floor was missing |
| 5 | "One installer covers all five" | **PARTIALLY FALSIFIED** | codex needs a TOML table, not a JSON write; the installer already refuses/splices per format. The **tier** field is pi-only and is written only there |
| 6 | "The customer wants the tools always loaded" | **CONFIRMED for presence, not for eagerness-at-any-cost** | `mcp-client`'s own #802 note: the hosted endpoint is cold for 15.55 s (~45 s idle) to 35.4 s (~100 s idle) against pi's **15 s** default connect budget, 0.30 s warm. Eager with the default budget is a session start with no tools, only louder |

### What "awesome" means here, in one line

The tools are **present on the first turn** (eager), the entry **declares** that
rather than inheriting it, the connect budget **covers the measured cold path**,
and if any of that cannot be achieved the install says so instead of printing
`26 tools registered`.

---

## 4 · What changed because of it

All in the same PR as this doc:

1. `bridge_entry` writes `"lazy": false` on a **tiered** harness (`pi` only), so the
   repo layer wins the field; `"timeoutMs": 60000` travels with it (§3 row 6).
2. `mcp_selfcheck.effective_tier()` + `Verdict.tier` / `tier_source` — the tier is a
   **separate fact from `status`**, computed from the **merged** entry, compared with
   `is True` because the loader tests `cfg.lazy === true` in JS and `1 === true` is
   false (truthiness would call an eager config lazy).
3. `Verdict.line()` says it on the OK line; `mcp-status --json` carries `tier` /
   `tier_source`. The **`mcp-status` exit codes stay 0/1/3** — that integer grades
   **loadability**, and folding a deliberate lazy choice into it would make the two
   indistinguishable. The **install** verb is a different caller with a different
   promise: it now exits **1** whenever it refused anything, so an install that
   landed lazy cannot exit 0 with the refusal only in prose (an unattended caller
   reads the status, not the message). `--uninstall` already did exactly that.
4. The installer reports the tier after the write: an `action` when eager, a
   **refusal** naming the layer that supplied `lazy` when not.
5. **The tier field belongs to the FILE, not to whoever installs next.** `pi` and
   `claude`/`claude-code` all declare the project `.mcp.json`, so a `claude`
   install replaces the entry `pi` reads — measured: it dropped `lazy`/`timeoutMs`
   and the effective pi tier returned to `('lazy', '~/.pi/agent/.mcp.json')`. A
   non-tiered harness now CARRIES the fields it does not set and says so, so one
   supported command cannot silently undo the other.
6. **A dry run predicts only what its own layer decides.** With the repo layer
   declaring `lazy: true`, a user-scope write lands underneath it and the install
   stays lazy — the dry run used to promise "eager (planned)" there while the real
   run refused. Both arms now answer the same question the same way.

Measured after the change, in the same worktree:

```text
tier BEFORE install: ('lazy',  '/home/cmux/.pi/agent/.mcp.json')
tier AFTER  install: ('eager', '<repo>/.mcp.json')
```

---

## 5 · Residuals (named, not absorbed)

1. **On plain `pi`, our `--harness pi` install writes a file pi does not read.**
   pi's built-in loader reads `.pi/mcp.json` / `~/.pi/agent/mcp.json` (harness docs,
   §2); we write `.mcp.json` / `~/.pi/agent/.mcp.json`, which is the **`mcp-client`
   extension's** convention (`HARNESS_LOADER_NOTES` already says a green proves the
   endpoint, not that pi loaded the file). A customer without that extension gets
   nothing from `tortoise onboard --harness pi` and no error. Filed separately — it
   is a different root (which file), not this one (which field).
2. **The print-only config shapes** (`__main__._harness_mcp_config`, mirrored in
   `website/.../welcome.html`) emit a pi entry with no tier field either, so a
   customer pasting that block inherits `lazy` the same way. Same root as this issue,
   different surface; recorded on #14897 rather than silently half-fixed.
3. **`_TOML_HARNESSES` verification**: `tortoise mcp-status` cannot parse Codex's
   TOML and reports `probe-unknown` (an abstention). Unchanged here; the matrix's
   codex row is sourced externally for that reason.

---

**Research rung:** 2 — `web_search` with `model="sonar"` passed explicitly, three
queries. Rung 1 (`seo-intelligence` MCP) is not loaded on this box. One query
returned `429 request_rate_limit_exceeded` and was re-run, not silently skipped.
`pi`'s row was sourced from the harness's own shipped documentation locally — no
network, no inference from an analogous harness.
