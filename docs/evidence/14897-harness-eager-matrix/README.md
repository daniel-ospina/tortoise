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

⛔ **WHICH LOADER PERFORMS THAT MERGE — and the answer is per-BOX, which is why
the resolver below prints `$HOME`, the user, the absolute path AND the hash.**
`mcp_selfcheck.read_entry` is our verifier's model of the per-field merge, and that
model describes the copy that implements `mergeMcpLayers` (`:806`, 16 refs —
`$AGENT_INFRA_PATH/extensions/mcp-client/index.ts`). It ALSO resolves one config path
first-found-wins with `~/.pi/agent/.mcp.json` as the fallback when the project has
none (`resolveMcpJsonPath` `:1218`) — those are two different functions, and
resolving WHICH FILE is read is not the same question as HOW the files combine.

On the box THIS note was written on (`HOME=/home/cmux`, user `cmux`,
`readlink -f` → `/home/cmux/.pi/agent/extensions/mcp-client/index.ts`), the deployed
copy measures **54,537 B · 1,376 lines · md5 `24b31d70…` · no `mergeMcpLayers`**, so
per-field inheritance does NOT apply there and the pre-fix `[lazy, sleeping]` is
**not attributable to it** on that box. A second lane reports 108,121 B · `e817c5a8…`
at the same *printed* path; that did not reproduce here, and a `$HOME`-relative
string resolves differently for a different user, which is exactly why the resolver
prints whose home it read. Either way **the fix is correct under both** (§4) — a
declared field needs no inheritance — which is the one conclusion this section
depends on.

⛔ **APPEND, DO NOT REPLACE.** Rows measured on different boxes are different
deployments; print the path you measured and add a row. The `54,537 B · 1,376-line ·
md5 24b31d70` figures also match an abandoned worktree copy
(`orchestrator/state/wt-stallfix/extensions/mcp-client/index.ts`), so a `find` result
is not a resolved path.

⛔ **APPEND, DO NOT REPLACE, when your box measures differently.** This passage has
been rewritten five times by lanes measuring different paths: the `54,537 B ·
1,376-line · md5 24b31d70 · mtime 2026-11-04` copy on this box is
`/home/cmux/orchestrator/state/wt-stallfix/extensions/mcp-client/index.ts` — an
abandoned WORKTREE, not `~/.pi/agent/extensions`, which was replaced on 2026-11-17.
Before replacing a row, print `stat -c '%n %s %y'` for the path you measured and add
a row; a different path is a different deployment and does not falsify this one.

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
| 1 | `tortoise/harness_onboard.py:249` (`bridge_entry`) | wrote `type`/`command`/`args`/`env`/`_comment` — **no `lazy`** |
| 2 | `$AGENT_INFRA_PATH/extensions/mcp-client/index.ts:806` (`mergeMcpLayers`) | repo wins *each field it SETS*, inherits *each field it OMITS*; `lazy` is in neither `HTTP_TRANSPORT_FIELDS` (:617) nor `STDIO_TRANSPORT_FIELDS` (:621), so nothing ever deletes it |
| 3 | `tortoise/mcp_selfcheck.py` (`read_entry`) | merged base+repo *correctly*, then no code ever **read** `lazy` |

An omission is not "eager". It is "whatever the layer below says".

⛔ **FIVE NOTES HAVE STOOD HERE; THIS ONE PRINTS THE COMMAND WITH EVERY FIGURE,**
because the churn came from figures quoted without their path. Measured on `cmux`
on 2026-11-30, re-run at 10:52, 10:59, 11:18, 11:45 and 11:48 UTC with identical
results:

```text
$ D=~/.pi/agent/extensions/mcp-client/index.ts ; S=$AGENT_INFRA_PATH/extensions/mcp-client/index.ts
$ stat -c '%n size=%s mtime=%y' "$D" "$S" ; wc -l "$D" "$S" ; md5sum "$D" "$S" ; rg -c mergeMcpLayers "$D" "$S"

$D  size=54537  mtime=2026-11-05 13:45:53     1376 lines   md5 24b31d70e26bb7f789531d3987dc3a87   merge: 0
$S  size=108121 mtime=2026-11-07 17:44:17     2192 lines   md5 e817c5a8d06702734ff6b1b5a899f805   merge: 16
```

| path | size · lines · md5 | mtime | `mergeMcpLayers` | what it implies |
|---|---|---|---|---|
| `~/.pi/agent/extensions/mcp-client/index.ts` (**deployed** on this box) | 54,537 B · 1,376 · `24b31d70…` | 2026-11-05 | **none** | ONE file, first-found-wins ⇒ nothing is merged per field |
| `$AGENT_INFRA_PATH/extensions/mcp-client/index.ts` (**source** tree) | 108,121 B · 2,192 · `e817c5a8…` | 2026-11-07 | `:806` (16 refs) | merges per field ⇒ an omitted `lazy` IS inherited |
| `~/.pi/agent/extensions/mcp-client/index.ts` — **the SAME deployed path, measured on `cmux` by a second lane at 11:05, 11:12, 11:40, 11:52 UTC** | 108,121 B · 2,192 · `e817c5a8…` | 2026-11-17 01:36:44 | `:806` (16 refs) | merges per field ⇒ per-field inheritance DOES apply here |

⛔ **TWO LANES READ THE SAME PATH ON THE SAME BOX AND GOT DIFFERENT FILES.** The
`$S` row above matches what the second lane measured on this box to the second
(`108,121 B`, mtime `2026-11-07 17:44:17`), so both were here — yet the `$D` rows
cannot both be true. A `54,537 B · 1,376-line · md5 24b31d70` copy **does** exist on
this box (an abandoned worktree, and a copy under `orchestrator/state/`), so the
most likely explanation is a `stat`/`find` result taken from one of those instead
of from the resolved `~/.pi/agent` path. **This block is the resolver, not a tie
break:**

```text
echo "HOME=$HOME user=$(id -un)"; date -u +%FT%TZ
P=$(readlink -f ~/.pi/agent/extensions/mcp-client/index.ts); echo "$P"
stat -c '%n size=%s mtime=%y' "$P"; wc -l < "$P"; md5sum "$P"; rg -c mergeMcpLayers "$P" || echo 0
```

Whichever row that prints is the answer for the box it is run on, and the fix does
not depend on it (below).

**The deployed copy does not merge fields — but it does still REACH the base, as
the whole config, when there is no project file.** Corrected here because an
earlier note said it "never consults the base", which is wrong in the case that
matters:

```text
$ sed -n '617p' ~/.pi/agent/extensions/mcp-client/index.ts
  return existsSync(homeFallback) ? homeFallback : null;      ← ~/.pi/agent/.mcp.json
$ rg -c 'incl\. ~/\.pi/agent fallback' <deployed> <source>
~/.pi/agent/extensions/mcp-client/index.ts:1352: …(searched up from ${searchedDir} incl. ~/.pi/agent fallback)
$AGENT_INFRA_PATH/…:2168:  `searched up from ${searchedDir})`        ← the copies WORD it differently
```

So: **the deployed loader resolves ONE file — the project's, else the base's — and
merges nothing**; the source loader merges the two per field. A machine-local
`lazy: true` therefore still decides the tier on this box whenever no project
`.mcp.json` names the server (the base *is* the file), and the fleet's base template
(`agent-infra/templates/.mcp.base.json`) carries `lazy: true`.

**Consequence, stated plainly:** the per-field inheritance story is true of the
SOURCE loader, and `mcp_selfcheck.read_entry` models exactly that — so the verifier
reproduced the omission→inherit mechanism. It is **not established** that this
box's pre-fix `[lazy, sleeping]` came from per-field inheritance rather than from a
first-found-wins read of a file that itself said `lazy: true`. Nothing in the fix
needs that resolved: **a declared `"lazy": false` is eager under the merging loader
(it wins the field) and is the only value there is under the first-found-wins one**,
which is why the entry declares it instead of relying on inheritance.

⛔ **METHOD, so this passage stops churning.** A figure quoted about "the deployed
copy" must be printed **with its path, size, mtime and hash in the same block** —
a peer report on this very PR labelled the agent-infra copy (2,192 lines,
`e817c5a8…`) as the deployed one, and a `rg 'incl\. ~/\.pi/agent fallback'` on this
box returns that string at `:1352` of the 1,376-line file, so the claim did not
reproduce. Line numbers are claims about ONE build: run the command, do not cite
another lane's.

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
