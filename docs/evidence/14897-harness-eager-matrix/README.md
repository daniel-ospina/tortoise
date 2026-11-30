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
the block below prints `$HOME`, the user, the absolute path AND the hash.**
`mcp_selfcheck.read_entry` is our verifier's model of the per-field merge, and that
model describes the copy that implements `mergeMcpLayers` (`:806`, 16 refs —
`$AGENT_INFRA_PATH/extensions/mcp-client/index.ts`). It ALSO resolves one config path
first-found-wins with `~/.pi/agent/.mcp.json` as the fallback when the project has
none (`resolveMcpJsonPath` `:1218`) — those are two different functions, and
resolving WHICH FILE is read is not the same question as HOW the files combine.

```text
echo "HOME=$HOME user=$(id -un)"; date -u +%FT%TZ
P=$(readlink -f ~/.pi/agent/extensions/mcp-client/index.ts); echo "$P"
stat -c '%n size=%s mtime=%y' "$P"; wc -l < "$P"; md5sum "$P"; rg -c mergeMcpLayers "$P" || echo 0
```

**NO OUTPUT IS PASTED HERE, DELIBERATELY.** This passage has been rewritten by
five lanes, each printing numbers it had measured — and two lanes measuring the same
*printed path* got different files, because `~/.pi/agent/...` is `$HOME`-relative and
a by-basename `stat`/`find`/`rg` will happily return a stale worktree copy. A pasted
block invites the next reader to argue with it instead of running it. **The command
above is the answer for your box; run it.**

The two readings that exist on this PR, recorded as data points rather than as
verdicts (each lane ran the block above):

| reading (attribution) | size · lines · md5 | mtime | `mergeMcpLayers` | what it implies |
|---|---|---|---|---|
| lane A, on `$HOME=/home/cmux`, seven times 10:52–12:18 | 54,537 B · 1,376 · `24b31d70…` | 2026-11-05 — lane A's own reading; see below, that path now holds lane B's build | 0 | one file, first-found-wins, base as fallback ⇒ no per-field merge |
| lane B, same printed path | 108,121 B · 2,192 · `e817c5a8…` | 2026-11-17 | 16 (`:806`) | per-field merge ⇒ an omitted `lazy` IS inherited |

Neither lane's reading can be dismissed, and **which one a given process executes
is a fact about that process's `$HOME` and its load path, not about this document.**
⛔ THE ROWS ARE DATED READINGS BY A NAMED LANE, NOT AN INVENTORY, AND NOTHING IN THEM
REPRODUCES AT THE PATH IT NAMES TODAY. Measured at this head: `$HOME`'s copy is
`108,121` B · `2,192` · `e817c5a8…`, mtime `2026-11-17 01:36:44` — lane B's build —
and the 1,376-line one survives only at `orchestrator/state/wt-stallfix`:
`54,537` B · `1,376` · `24b31d70…`, mtime `2026-11-04 04:56:58`. So a row's `$HOME`
attribution and its mtime are THAT lane's observation about THAT path at THAT time,
and a present-tense claim about either is a claim that expires — which is why §1 no
longer asserts a `mergeMcpLayers` line number as *the* one, and why the command above
is the answer for your box.
⛔ AN EARLIER REVISION OF THIS PARAGRAPH CLAIMED A RE-CHECK AND DID NOT SURVIVE ITS
OWN: it said the `wt-stallfix` path "no longer holds a 1,376-line file (2,745
lines)". It does, with the figures above. Removed rather than "corrected" in place —
a line claiming a re-check it did not survive is the same defect as the "CORRECTED"
note §1 already lost to a stale copy.

**The consequence that DOES hold, and is the only one the fix needs:**

**The one thing the fix depends on holds under BOTH:** a declared
`"lazy": false` is eager under the merging loader (it wins the field) and is the
only value there is under the first-found-wins one — which is exactly why the entry
declares it instead of relying on inheritance, and why the tier is also *reported*
so a box that lands lazy says so instead of greening.

**And under either reading a machine-local `lazy: true` can still decide the tier** —
the config resolver falls back to `~/.pi/agent/.mcp.json` as the WHOLE config when
the project has none (`resolveMcpJsonPath` `:1218`; the fallback assignment is at
`:1289`, and the warn string at `:2172`), and the fleet's base template
(`agent-infra/templates/.mcp.base.json`) carries `lazy: true`. `read_entry`'s merge
models the merging loader, which is the conservative model for that question.

**Consequence, stated without picking a winner:** the verifier reproduces the
omission→inherit mechanism (its model merges per field), and it is not established
which of the two readings this particular box's pre-fix `[lazy, sleeping]` came from.
Nothing in the fix needs that resolved.

⛔ **METHOD, so this passage stops churning.** A figure quoted about "the deployed
copy" is meaningless without **the path, size, mtime and hash printed in the same
block**, and without the `$HOME`/user it was read under — a `~`-relative path
resolves per user, and a by-basename `stat`/`find`/`rg` will return a stale worktree
copy without saying so. That is the whole of the disagreement above, and it is why
this section now prints the command instead of an output, and records both readings
as attributed data points. **Do not add a "this one is the real one" paragraph;** add
a row with the command's output and its `$HOME`. Line numbers are claims about ONE
build.

---

## 2 · The matrix

The harness list is the CLI's own (`tortoise onboard --harness`): `claude`,
`claude-code`, `pi`, `codex`, `cursor` (`tortoise/__main__.py:18771` — the
`choices=[…]` of the `onboard` group's `--harness`; a line number in a
file this PR edits moves, so re-measure it rather than trusting this one).

| harness | config we write · source | format | eager / lazy mechanism | instruction surface we write | hook seam (`CAPTURE_SEAM`) | verified |
|---|---|---|---|---|---|---|
| **pi** | `.mcp.json` (project) · `~/.pi/agent/.mcp.json` (user) — `mcp_selfcheck.HARNESS_CONFIG_PATHS:136` | JSON, `mcpServers.<name>` | **TIER EXISTS**: `mcp-client` reads `cfg.lazy === true` — `:1364` (also `:1682`, `:1938`) in the 2,192-line copy, `:681`/`:873`/`:1125` in the 1,376-line one (§1 records BOTH readings for this box and prints the resolver). Absent/false ⇒ connected at startup. ⛔ pi's **built-in** loader is a *different* file set (`.pi/mcp.json`, `~/.pi/agent/mcp.json`, keys `enabled`/`exposure`/`toolExposure`) — external doc: `@earendil-works/pi-coding-agent/docs/mcp.md` §"Configure servers" | `AGENTS.md` (`INSTRUCTION_FILES`) | `tortoise/pi-hooks/tortoise-capture.ts` | file:line **and** the harness's own shipped docs |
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
   promise: it now exits **non-zero** whenever it refused anything (1, or the verdict's own
   **3** when the probe could not run), so an install that
   landed lazy cannot exit 0 with the refusal only in prose (an unattended caller
   reads the status, not the message). `--uninstall` already did exactly that.
4. The installer reports the tier after the write: an `action` when eager, and when
   the effective entry is `lazy` a sentence naming the layer that supplied it — a
   **refusal** (install exits non-zero) when the lazy tier is THIS install's own
   harness's, and a reported `action` when it belongs to a DIFFERENT harness that
   merely shares the written file (`_report_tier`'s
   `tiered != canonical_harness(harness)` branch — cited by NAME, not by line: a line
   number inside a file this PR edits moves, and did). ⛔ THE ASYMMETRY
   IS DELIBERATE, not an oversight: a `claude` install cannot fix a machine-level
   `pi` setting, so failing it would red a legitimate configuration — the same
   objection that rejected "make a lazy verdict exit non-zero" on the issue, one
   step further out. Measured: `write_config("claude", …)` over a base declaring
   `lazy: true` → `refusals=0`, one `action` naming the inherited layer and `pi`.
5. **The tier field belongs to the FILE, not to whoever installs next.** `pi` and
   `claude`/`claude-code` all declare the project `.mcp.json`, so a `claude`
   install replaces the entry `pi` reads — measured: it dropped `lazy`/`timeoutMs`
   and the effective pi tier returned to `('lazy', '~/.pi/agent/.mcp.json')`. A
   non-tiered harness now CARRIES the fields it does not set and says so, so one
   supported command cannot silently undo the other.
6. **A dry run predicts only what its own layer decides.** With the repo layer
   declaring `lazy: true`, a user-scope write lands underneath it and the install
   stays lazy — the dry run used to promise "eager (planned)" there while the real
   run refused. The two arms now REFUSE identically, remedy included, in every cell
   measured — and the pending entry decides the predicted tier in BOTH directions,
   not only the "pre-write lazy, entry declares false" one: `_carry_tier_fields` can
   copy a `lazy: true` onto the entry being written, which turns a pre-write EAGER
   into a post-write LAZY, and the rehearsal said "connected at SESSION START
   (planned)" for an install that landed lazy (2 of 264 cells; 8 more dropped the
   lazy sentence). The remaining difference is a FIRST install, where there is no
   entry to classify yet: the rehearsal says nothing about the tier and the run that
   writes the entry reports it. That is a gap in what the dry run can know, not two
   answers to the same question.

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
2. **The print-only and BY-HAND config shapes** emit a pi entry with no tier field,
   so a customer pasting one inherits `lazy` the same way. Same root as this issue,
   different surface. What this PR fixed and what it did not, stated separately, so
   the residual does not misdescribe its own diff:

   - **FIXED here:** `tortoise/onboarding/SKILL.md`'s by-hand block. It now shows the
     `pi` variant with `"lazy": false` and `"timeoutMs": 60000` (measured to be
     `bridge_entry("pi")` minus `type` and `_comment` — a by-hand recipe omits
     `type`, which `test_skill_cursor_and_pi_rows_omit_type` requires), says why the
     budget is there, and its
     trailing sentence no longer claims the tierless block is what `--harness pi`
     installs.
   - **STILL OPEN:** `__main__._harness_mcp_config` — the print-only `pi`/`cursor`
     shapes live in `website/apps/dashboard/src/harnesses.js`
     (`PI_MCP_CONFIG_ENV:211`, `CURSOR_MCP_CONFIG_ENV:200`, rendered copy in
     `src/wizardRenderedCopy.snapshot.json`), not in
     `website/apps/dashboard/public/welcome.html`, which carries no MCP config at all
     (measured: `grep -ci mcp` → `0`; the stale `welcome.html` pointer is copied from
     `tortoise/__main__.py`'s own comment, same gap) — and the **Claude Code**
     `.mcp.json` recipe in
     `docs/quickstart-cloud.md` — the same project file `pi`'s extension reads, so
     pasting it over a lazy machine base reproduces #14897 for `pi` (that recipe
     carries a one-line warning; the block itself is unchanged, because what the
     decision's rejected-alternative 2 rules out is a **BLANKET install-time
     `lazy: false` for all five harnesses** — an unknown key written into configs we
     do not own, `TIERED_HARNESSES = {"pi"}` — not a user pinning the shared project
     file by hand, which is exactly what the warning tells them to do).
3. **`_TOML_HARNESSES` verification**: `tortoise mcp-status` cannot parse Codex's
   TOML and reports `probe-unknown` (an abstention). Unchanged here; the matrix's
   codex row is sourced externally for that reason.

---

**Research rung:** 2 — `web_search` with `model="sonar"` passed explicitly, three
queries. Rung 1 (`seo-intelligence` MCP) is not loaded on this box. One query
returned `429 request_rate_limit_exceeded` and was re-run, not silently skipped.
`pi`'s row was sourced from the harness's own shipped documentation locally — no
network, no inference from an analogous harness.
