---
title: "Evidence — #14904, which file each pi MCP loader reads (and what the installer wrote)"
type: evidence
domain: platform
doc_status: final
created: 2026-12-01
subjects.team: epistemic-team
aboutSubjects: Tortoise MCP onboarding, pi coding agent loader paths
aboutObjects: "#14904, #14933, mcp_selfcheck.py, harness_onboard.py, HARDCASE: loader-path defect class"
---

# #14904 — which file each pi loader reads, and what the installer wrote

**Status:** evidence record for the fix in this PR. Every path and line number below was read at the
head this document ships in. A line number is a claim about one build: re-check with the `grep`
command beside each row rather than trusting the integer.

---

## 1 · The two loaders, quoted from their own sources

pi has **two** MCP loaders, and they read **different files**. Neither is a fallback for the other.

### 1a · pi's BUILT-IN loader

`@earendil-works/pi-coding-agent/docs/mcp.md:32`:

> *"Pi reads user-level servers from `~/.pi/agent/mcp.json` and project servers from `.pi/mcp.json`.
> Project configuration is read only after project trust
> (`docs/security.md#understand-project-trust` — a path relative to pi's own `docs/`) is
> granted. A project entry replaces a user-level entry with the same name."*

⛔ **THE SENTENCE AFTER THAT ONE IS THE OTHER HALF, AND MODELING ONLY THE FIRST WAS A
FALSE DOWN.** `docs/mcp.md:34`:

> *"A project entry without `command`, `url`, or `type` overrides only `enabled`, `exposure`, and
> `toolExposure` of the user-level server with the same name and keeps the rest, including `env`,
> `headers`, and `auth`."*

which is `isOverride()` in `dist/extensions/mcp/config.js` — `command === undefined && url ===
undefined && type === undefined`. A project layer declaring `{"enabled": false}` therefore turns the
USER server off; it does not replace it, and it does not make the base disappear. Modeling only the
replacement arm made `classify` answer `command-missing` ("the harness cannot load it") about a server
`pi mcp list` reported as loaded. Also from that file — and this is CONTROL FLOW, not a footnote: on ANY validation error the
override or project entry is **discarded and the base kept** (`servers.set` is never reached), and an
override carrying a key outside `enabled`/`exposure`/`toolExposure` is refused the same way. So
validation is ATOMIC: one bad value means nothing in that layer is applied.

Its eager mechanism is **`exposure`**, and its default is *not* eager — `docs/mcp.md:195`:

> *"`codemode` (default) — Callable from codemode scripts, but **neither declared to the model nor
> listed in the codemode description**."*

So on this loader an entry that omits `exposure` connects a server whose tools the model never sees —
the same "present and invisible" failure as `lazy: true` (#14897), one loader over.

⛔ **The project layer is gated.** Measured in an untrusted repo, `pi mcp list`:

```text
No MCP servers configured. Add them to <HOME>/.pi/agent/mcp.json or .pi/mcp.json.
<repo>/.pi/mcp.json is ignored because the project is not trusted. Start pi in the project to trust it.
```

### 1b · the `mcp-client` EXTENSION

`$HOME/.pi/agent/extensions/mcp-client/index.ts` (the DEPLOYED build, `c34d984b…`) →
`resolveMcpConfigPaths` (`grep -n 'export function resolveMcpConfigPaths' index.ts` → `:1247`):

* **repo layer** — walk **up** from the cwd looking for `.mcp.json` (`:1268`), stopping at the git
  top-level when one resolves; absent is normal.
* **base layer** — `~/.pi/agent/.mcp.json` (`:1288`), resolved **whether or not** a repo file was found.
* merged **per server, then per field**, the more specific layer winning each field it SETS.

⛔ THOSE OFFSETS ARE THE DEPLOYED BUILD'S. Run the same `grep` at agent-infra's committed source
(`999c7eb1…`) and you get `:1351` (`mergeMcpLayers` `:910`, `resolveMcpJsonPath` `:1322`); the two files
are identical over this region, offset by the 104 lines the later build added. Printing one path's offsets
beside the other path's digest is the same confusion §1b's last paragraph was rewritten to end — so the
path above is named, not implied.

Its eager mechanism is **`lazy`** (tested as `cfg.lazy === true`), plus `timeoutMs`.

⛔ **THIS PARAGRAPH HAS BEEN REVERTED SEVEN TIMES BY TWO LANES ON THE SAME BRANCH, AND A PRINTED
`$HOME` DID NOT SETTLE IT.** Two readings keep returning for the extension pi LOADS —
`c34d984b…` / 108121 bytes / 2192 lines, and `54537` / 1376 lines / `9e21edd0…` — and BOTH of the
recent transcripts print `HOME=/home/cmux` and `hostname` = `cmux`. So the variable was not the
disagreement. The block below is the one that reproduces here, and it prints the MACHINE IDENTITY
as well, because two boxes can share a hostname and a home path; it then ENUMERATES the builds by
size, since a dispute about which artifact is deployed cannot be settled by describing one file:

```text
$ echo "HOME=$HOME"; hostname; cut -c1-12 /etc/machine-id; date -u
HOME=/home/cmux
cmux
6f3fcf06dc9a
Wed Dec  2 11:46:34 UTC 2026
$ sha256sum "$HOME/.pi/agent/extensions/mcp-client/index.ts" \
            /home/cmux/agent-infra/extensions/mcp-client/index.ts
c34d984b7be9a78c54a0ca3ba34b56fbff44d7f3806feebc002a8e0f404618c2  /home/cmux/.pi/agent/extensions/mcp-client/index.ts
999c7eb1512524db0e7ff2b91c0ee3fb7e078cc2fefa70060ce05df81327f7c6  /home/cmux/agent-infra/extensions/mcp-client/index.ts
$ stat -c '%s %y' "$HOME/.pi/agent/extensions/mcp-client/index.ts"
108121 2026-11-19 22:24:37.790155495 +0000
$ stat -c '%s %y' /home/cmux/agent-infra/extensions/mcp-client/index.ts
137525 2026-11-30 16:28:58.070201533 +0000
$ wc -l < "$HOME/.pi/agent/extensions/mcp-client/index.ts"                          → 2192
$ wc -l < /home/cmux/agent-infra/extensions/mcp-client/index.ts                    → 2745
$ grep -c mergeMcpLayers "$HOME/.pi/agent/extensions/mcp-client/index.ts"          → 16
$ grep -n 'export function mergeMcpLayers' "$HOME/.pi/agent/extensions/mcp-client/index.ts"
806:export function mergeMcpLayers(
$ grep -n 'export function resolveMcpConfigPaths' "$HOME/.pi/agent/extensions/mcp-client/index.ts"
1247:export function resolveMcpConfigPaths(startDir: string = process.cwd()): McpConfigPaths {
$ grep -n 'export function resolveMcpJsonPath' "$HOME/.pi/agent/extensions/mcp-client/index.ts"
1218:export function resolveMcpJsonPath(startDir: string = process.cwd()): string | null {
$ find /home/cmux/agent-infra/.worktrees -maxdepth 4 -name index.ts -path '*mcp-client*' \
    | while read f; do printf '%s %s\n' "$(stat -c %s "$f")" "$(sha256sum "$f" | cut -c1-12)"; done \
    | sort | uniq -c | sort -k2 -n
      2 54537 9e21edd0fc91
      2 62634 b5792db7832d
     31 108121 c34d984b7be9
     19 137525 999c7eb15125
```

That reading was reproduced on `6f3fcf06dc9a` at `11:46:34Z` and it is the one this record stands on:
**the build pi LOADS on this box is the `mergeMcpLayers` build** (`c34d984b…`, 108121 bytes, 2192 lines,
`resolveMcpConfigPaths :1247`, `mergeMcpLayers :806`), and agent-infra's committed source is a LATER
build still (`999c7eb1…`, 137525 bytes, 2745 lines). ⛔ The transcript that printed `9e21edd0…` / `54537`
/ `1376` / `:580` **under the loaded path** did not measure that path: those values are the 54537-byte
build checked out in `agent-infra/.worktrees/fix-2987|fix-3037/…`, which the enumeration above prints.
The reversal loop was therefore not two boxes behind one hostname — it was a WORKTREE's digest printed
under the deployed path. That is why the enumeration was added, and why a name plus a home cannot settle
it: only the digest AT THE PRINTED PATH can.

§5's residual bullet printed the same OLD reading (that this box runs the single-path build, `9e21edd0…` /
`54537` / `:580`, with `mergeMcpLayers` ABSENT). That is refuted by the block above, so the bullet's
measured integers are corrected in the same pass as this paragraph: what is open is a VERSION LAG on the
deployed path, not a different merge shape.

The description just above — repo layer walked up, base layer `~/.pi/agent/.mcp.json` resolved either
way, per-field merge with the more specific layer winning, eager `lazy`/`timeoutMs` — is what the build
pi LOADS here does (`:1247`/`:806`), which is also what `Loader(… merge_mode="field-delta")` models.
agent-infra's committed source is one build AHEAD of it (`999c7eb1…`, 2745 lines), so what is open is a
VERSION LAG on the deployed path, not a different merge shape: §5 states that gap at the size this
measurement gives it.

⚠️ The lesson, recorded because it cost seven reversals: **a measurement of a `~`-relative path must
print `$HOME`, `hostname`, the machine id — and the digest AT THE PRINTED PATH**, and a `⚠️ CORRECTED`
marker never made any of these versions right; only a re-measurement did. A `find`-style enumeration of
every copy named `index.ts` is NOT evidence about the loaded path: this box carries at least three
different `mcp-client` builds under `agent-infra/.worktrees/`.

### 1c · both run at once

The built-in is replaced only by an extension that registers `/mcp` (`docs/mcp.md` §"Other MCP
extensions"). `mcp-client` registers tools and hooks, **not** `/mcp` — `grep -n 'registerCommand'
index.ts` → no match. So on a fleet box **both** loaders are live, each reading its own pair. That is
why the fix writes ONE pair (the running loader's): the same server name in both pairs is two
connections and a duplicate `mcp__tortoise__*` surface.

---

## 2 · What the installer wrote, and the delta

Before this PR `tortoise/mcp_selfcheck.py` declared pi's files as the extension's pair only:

```python
HARNESS_CONFIG_PATHS["pi"] = (".mcp.json", "~/.pi/agent/.mcp.json")
```

and `HARNESS_LOADER_NOTES["pi"]` said so in prose — *"this proves the ENDPOINT answered, not that this
install reads the file"*. The installer then wrote `.mcp.json` **on every box**, and the verifier read
back the file it had just written.

| box | file written (pre-fix) | file the running loader reads | result |
|---|---|---|---|
| pi with `mcp-client` | `.mcp.json` | `.mcp.json` | correct |
| pi **without** it (the customer's) | `.mcp.json` | `.pi/mcp.json` / `~/.pi/agent/mcp.json` | **written, never read** |

Measured on a scratch HOME with no extension, running the real binary:

```text
$ HOME=/tmp/h-stub /usr/local/bin/pi mcp list        # entry in <repo>/.mcp.json
No MCP servers configured. Add them to /tmp/h-stub/.pi/agent/mcp.json or .pi/mcp.json.
```

The two `/tmp/...` paths in that message are the SAME one: pi derives the agent dir from the run's own
`$HOME` (`dist/config.js::getAgentDir` — `PI_CODING_AGENT_DIR`, else `join(homedir(), ".pi", "agent")`),
so the printed home can only ever be the home the command ran with. An earlier cut of this block printed
`HOME=/tmp/r-a` above output naming `/tmp/h-stub` — a transcript from one environment pasted under a
command from another, which reproduces nothing; re-measured here, the printed home equals the run's `$HOME`.

and `tortoise mcp-status` greened the same config, because its live call probes the **endpoint**.

---

## 3 · What the installer writes now

`tortoise/mcp_selfcheck.py`:

* `Loader` — `grep -n '^class Loader' tortoise/mcp_selfcheck.py` — a loader's layers, its **project-trust gate** (`True` / `False` / `None` =
  not established), and its **tier field**.
* `HARNESS_LOADERS` — `grep -n '^HARNESS_LOADERS' tortoise/mcp_selfcheck.py` — pi has `mcp-client` and `pi-builtin`; the other four harnesses have one
  loader each, with `trust_gated_project=None` where the harness's gate is **not established** (said,
  not assumed).
* `active_loaders` — `grep -n '^def active_loaders' tortoise/mcp_selfcheck.py` — detection: the extension's directory (user or project root) and pi's
  `extensions` setting (`-mcp-client`, `-builtin:mcp`), so "installed but disabled" is its own answer.
* `pi_project_trust` — `grep -n '^def pi_project_trust' tortoise/mcp_selfcheck.py` — the trust decision is **READ, not assumed**: pi records it in
  `~/.pi/agent/trust.json` (`docs/security.md` §"Project trust") with a nearest-ancestor lookup, and
  falls back to the global `defaultProjectTrust`. Proven trust means the project layer IS read (so the
  verdict resolves through it); proven denial and `"ask"`/absent stay ABSTENTIONS, with the denial
  stated as a denial because its remedy (`/trust`, `--approve`) is a different one.
* `Verdict.loader` + three classes: `loader-ignores-file` (DOWN, exit 1 — the pre-fix shape),
  `project-not-trusted` (ABSTENTION, exit 3), `no-loader` (DOWN, exit 1).

`tortoise/harness_onboard.py`:

* `_config_path` — `grep -n 'def _config_path' tortoise/harness_onboard.py`; the `--scope auto` branch is `grep -n 'if scope == "auto"' tortoise/harness_onboard.py` writes the layer the running loader reads
  **unconditionally**: the project layer, except where that layer is KNOWN to be trust-gated, where the
  user layer is the one read on every session. Explicit `--scope project|user` is honoured exactly.
* `bridge_entry` — `grep -n '^def bridge_entry' tortoise/harness_onboard.py` — the eager key is the **loader's**: `lazy: false` + `timeoutMs` for the
  extension; `exposure: "direct"` + `timeout: 60` (seconds) for the built-in.

---

## 4 · Proof

### 4a · the loader actually reads it (scratch HOME, real binary)

A minimal local stdio MCP server (one tool, `ping`) stood in for the hosted endpoint, because the
hosted endpoint refuses this box's stored credential (`401`, see §5) — and the credential is a
separate axis from the path:

```text
$ HOME=<scratch> /usr/local/bin/pi mcp list        # <scratch>/.pi/agent/mcp.json
stub: connected, 1 tool (direct, global)
  python3 /tmp/mcp_stub.py
  tools: ping
```

`(direct, global)` is the loader reporting `exposure: "direct"` — the tools are declared to the model,
no `mcp_load` and no `tool_search`. The same file written by `tortoise onboard --harness pi` on that
box carries exactly that key.

### 4b · `tortoise onboard --harness pi`, plain-pi box

`render()` prints exactly four things — the diffs, the action lines (each prefixed `·`), the
refusal lines (each prefixed `⛔`), and the verdict line
(`tortoise/harness_onboard.py::render`). It does NOT print `wrote:` or `entry:`, so this
block is the OUTPUT plus a description of the written entry, and the two are marked as such:

```text
  · loader: pi-builtin (pi's built-in MCP support is enabled (the default)) is the mechanism that reads /tmp/h-e2e/.pi/agent/mcp.json
```

…preceded by the `+` diff of `/tmp/h-e2e/.pi/agent/mcp.json`, which is where the written entry is
visible: `type`/`command`/`args`/`env` plus `"exposure": "direct"` and `"timeout": 60`. ⛔ An earlier
cut of this block presented those two facts as TRANSCRIPT LINES the command never emits — the same
"reproducer that does not reproduce" class §1b records, so it is corrected here rather than tidied
away.

### 4c · red pre-fix, green post-fix (the test suite)

`tests/test_14904_pi_loader_path.py` (the base run below covers the ORIGINAL 19). The **base-commit** run (a throwaway worktree at
`c83f59b67d` with only the test file copied in) was measured on the 19-test file this paragraph was
written against:

```text
18 failed, 1 passed
```

The single pass is the unchanged-behaviour pin (`a_fleet_pi_install_still_writes_the_extension_project_layer`).
At the fix's head the file passes in full — re-run it rather than reading an integer here: a test COUNT beside a claim goes stale every review round, which is the `carried figure` class `config/ci-surfaces.yml` reds elsewhere in this tree.

⛔ THE TESTS ADDED SINCE ARE NOT PART OF THAT 18/1 RUN, and several are RED ON THE BASE BY
CONSTRUCTION: they call helpers that do not exist at `c83f59b67d` (`pi_project_trust`,
`_entry_validation_error`), so the base run would red on an `AttributeError` rather than on an
assertion. The honest statement is that they pin the CURRENT behaviour and discriminate against the
PRE-FIX VERDICT, not that the measured 18/1 covers them. Re-measure both sides rather than reading
18/1 as coverage.

⛔ THE TRUST CLASS IS PROVEN THE SAME WAY, because it was the one place the first cut could not
answer its own question: `pi_project_trust` reads `~/.pi/agent/trust.json`, so a repo `pi mcp list`
reports as `connected … (direct, project)` must NOT come back `project-not-trusted`. Covered by
`test_a_SAVED_trust_decision_greens_the_project_layer`,
`test_the_saved_trust_decision_is_resolved_by_NEAREST_ANCESTOR`,
`test_a_DENIED_trust_decision_says_DENIED_and_names_the_remedy_that_clears_it`,
`test_the_global_default_trust_setting_is_read_both_ways`,
`test_a_BOOLEAN_defaultProjectTrust_is_NOT_a_decision`,
`test_a_store_pi_would_REJECT_cannot_give_proven_trust`
and `test_project_scope_no_longer_reports_the_trust_class_on_a_trusted_box`.

---

## 5 · Not claimed, and not silently absorbed

* **No recorded model-driven tool call.** The loader was proved to read the file and register the tool
  (`pi mcp list` → `tools: ping`), but a *model* calling it needs a session and a working credential,
  and the credential on this box is refused:

  ```text
  $ tortoise mcp-status --live
  Tortoise MCP: DOWN [auth-rejected] … 401 Unauthorized … the key is present but invalid, revoked, or
  for another organization; re-mint it and re-verify
  ```

  That 401 reproduces **without** this change and is a credential state, not a config state. The
  product-side proof is the loader reading the file; the credential is a separate, named refusal.
* **Claude Code / Cursor project-layer trust gates are `None` (UNKNOWN).** They are declared as
  not-established rather than guessed: a guess here is how a green becomes a false pass.
* **The dashboard's print-only config blocks** (`website/apps/dashboard/src/harnesses.js`) still emit
  the extension's shape for pi. They are a copy-paste surface, not the installer; same root, different
  surface, named here as OPEN rather than half-fixed.
* **The detector does not read the deployed extension's VERSION.** The `Loader(…
  merge_mode="field-delta")` model describes the build with `resolveMcpConfigPaths` (`:1247`)
  and `mergeMcpLayers` (`:806`) — and that IS the build pi loads on `cmux`, measured (§1b prints the
  digest, size, line count and offsets AT the loaded path): `~/.pi/agent/extensions/mcp-client/index.ts`
  is `c34d984b…`, `108121` bytes, `2192` lines, `resolveMcpConfigPaths :1247`, `mergeMcpLayers`
  present (×16) at `:806`, `resolveMcpJsonPath :1218` — while agent-infra's committed source is a
  LATER build still (`999c7eb1…`, `137525` bytes, `2745` lines). ⛔ WHAT THIS BULLET USED TO SAY, and
  why it was wrong: it claimed `cmux` RUNS THE OTHER SHAPE — `9e21edd0…`, `54537` bytes, `1376` lines,
  `:580`, `mergeMcpLayers` ABSENT — and that reading printed a digest taken from
  `agent-infra/.worktrees/fix-2987|fix-3037/…` under the deployed path (§1b enumerates the copies).
  The shape question is settled in the model's favour; what remains genuinely open is narrower:
  (a) nothing verifies WHICH build a box runs, and the deployed one here is **a version behind** the
  shipped source (`108121` vs `137525`), so anything that landed after `11-19` is simply not there —
  invisible to a detector that models the source shape;
  (b) the user-scope hazard listed here is **withdrawn for this box**: it needs the OLDER single-path
  loader, whose `resolveMcpJsonPath` prefers the first `.mcp.json` walking up from the cwd; the loaded
  build resolves the base layer whether or not a repo file exists (`:1288`), so
  `write_config(scope="user")` is read here. It stays named as one more reason the version gap
  matters — a box still on the `54537` build would get it — and the fix for the whole class is version
  detection, which is larger than this PR's subject.
* **`_other_active_declaration` walks only CREDITED loaders.** An "is it installed" answer this
  module genuinely cannot decide (an ignore rule that could hide the extension, a settings spelling
  it does not model) leaves that loader uncredited, and the duplicate warning then cannot see a live
  declaration belonging to it. Round 15 narrowed the ignore-rule predicate so the measured fleet
  shape no longer lands here (§6); the residual class is named, not absorbed.
* **A `/mcp`-REGISTERING extension replaces the built-in, and this module still credits `pi-builtin`
  from `settings` alone.** pi's `docs/mcp.md` §"Replace the built-in MCP support": an installed extension
  that registers `/mcp` (e.g. `pi-mcp-adapter`) *"replaces the built-in MCP support for sessions. Pi then
  does not read `mcp.json`"*. Nothing in `extensions` changes, so on such a box `active_loaders("pi")` is
  `('pi-builtin',)`, `onboard --scope auto` writes the built-in's layer, the OK line names `pi-builtin` as
  "the mechanism that reads" it, and `classify` resolves through that file — while pi reads neither file.
  That is #14904's own shape through the one arm this module treats as unconditional; the detector decides
  the built-in from the token list, not by asking whether something replaced it. **OPEN, declared here
  rather than fixed**: believing the green is not allowed, but nor is the alternative this PR rejects (§6) —
  scanning extension sources for `registerCommand("mcp"` would be exactly the from-the-outside mirroring that
  §6's OVERRIDES line refuses, and refusing every box that has such an extension would break the installs
  the adapter supports. The remedy is a question for pi itself (a queryable "which loader is live" answer),
  and it is recorded on #14904 so it is not lost here.
* **No MCP tool or public SDK surface change.**

---

## 6 · The loader-DETECTION limits, stated so they are not re-litigated

**OVERRIDES:** the industry practice of mirroring a vendor's resource-matching rules (glob
`!`/`+`/`-` resolution against a base dir) — **not done here**. pi resolves those tokens with
`minimatch` over the resolved file path, its basename and the absolute path, per root; five review
rounds tried to reproduce that from the outside and each was right about the shapes it modelled and
wrong about the next one. Every miss in the CREDIT direction is #14904 itself.

So detection is deliberately coarse, in the ONE direction that cannot green:

* `builtin:<name>` — `+`/`-` are read EXACTLY (`+builtin:mcp`, `-builtin:mcp`), project overriding
  user, which is the spelling pi's own docs pin. ⚠️ **A `!` token IS evaluated** (narrowed in #14933's
  review round 9; the previous cut of this bullet said it was not): it is matched against
  `builtin:<name>` with a small minimatch translation (`**`, `**/`, `*`, `?`, braces, `@(…)`), so
  every form pi honours — `!**`, `!*`, `!**/*`, `!**/builtin:mcp`, `!{builtin,other}:mcp`,
  `!builtin:@(mcp)` — still decides DISABLED, and so does `!builtin:\mcp`, because a backslash is
  minimatch's ESCAPE. ⛔ The pattern is NOT normalised: pi applies `toPosixPath(normalizePath(pattern))`,
  and pi's `normalizePath` is not node's `path.normalize` — it does not collapse `./`, so
  `!./builtin:mcp` excludes nothing in pi. A review round that measured node's `path.normalize`
  claimed it did and the mirror briefly refused those installs; falsified in the next round. The
  reason for the narrowing is measured: the blanket
  rule made `{"extensions": ["!**/*.test.ts"]}` — a pattern pi's matcher cannot apply to
  `builtin:mcp` — empty the creditable loaders, so `tortoise onboard --harness pi` refused itself
  with a remedy the user had already satisfied. Any pattern the translator CANNOT represent
  (`[a-z]`, `+(…)`, `*(…)`, `?(…)`, `!(…)`, a brace RANGE like `{b..n}`) answers UNDECIDED, and
  undecided is never
  credited — the installer then refuses to write, rather than writing and greening a file nothing
  reads.
* ⛔ **TWO PRECEDENCE RULES, NOT ONE.** The GLOBAL list is a SET (`isEnabledByOverrides`: `!`, then
  `+`, then `-`, so `-` beats `+` whatever the order); a PROJECT list is LAST-MATCH-WINS
  (`applyAutoloadDisabledPatterns` overwrites per matching token in array order), so
  `["-builtin:mcp","+builtin:mcp"]` is ENABLED in a project and DISABLED in the global file. One
  function for both was wrong in both directions.
* an extension is credited only when pi would actually LOAD it — and any condition this module cannot
  evaluate faithfully makes it UNDECIDED, which is never credited: an extensions root carrying a
  `.gitignore`/`.ignore`/`.fdignore` rule that COULD hide this extension (pi's `ignore` semantics
  exclude `**/mcp-client`, which `fnmatch` does not). ⛔ THE RULE IS ABOUT THE CANDIDATE, NOT THE FILE
  (#14933 round 14, P1): asking "does this root carry any rule at all" answered UNDECIDED for
  agent-infra#2841's `*.test.ts`/`*.spec.ts` mitigation, and on the fleet box — where that file lives
  in `~/.pi/agent/extensions/` — `active_loaders('pi')` then answered `('pi-builtin',)` **while the
  session was running `mcp-client`'s own `mcp_load` tools**. The installer wrote the built-in's user
  layer beside the extension's still-live `.mcp.json`: two live declarations, produced by the guard
  meant to prevent them, and invisible to `_other_active_declaration` because that only walks
  CREDITED loaders. Any construct whose ignore semantics this does not reproduce — `/`-anchored, `**`,
  brace alternation, backslash escapes — is still UNDECIDED; a rule that cannot name `mcp-client`,
  `mcp-client.ts`, `mcp-client/index.ts` or `mcp-client/index.js` decides nothing. Then: an
  auto-scanned FILE that is not a `.ts`/`.js` module, a `pi.extensions` value that
  is not an ARRAY of strings, and a settings entry that is not absolute or `~`-rooted (pi resolves it
  against its own `baseDir`), a `+`/`-` builtin token whose subject is not one pi's matcher tests
  — `basename('builtin:<name>')`, which is the whole string, `../builtin:<name>` for the project
  list (pi's `matchesAnyPattern` tests `relative(baseDir, filePath)`, and `path.relative` resolves the
  relative `to` against the process cwd), and, for the GLOBAL list whose `baseDir` is the agent dir,
  the subject is `<cwd>/builtin:<name>` RELATIVE TO THAT AGENT DIR — so any token that steps out of
  its base directory is UNDECIDED when that computed subject does not match it (round 22, P1: the
  subject IS computable, `_pi_builtin_cwd_subject`; omitting it credited the builtin against a
  matching global exclusion) —
  pi normalises a leading `./`, and any other spelling of the same resource is
  undecided — `-./builtin:mcp` disabled it there and credited it here.
  ⛔ `!../**`, `!../*` and `!../builtin:mcp` are a PROJECT-list measurement (`baseDir =
  <cwd>/.pi`, subject `../builtin:mcp`, all four match), and a previous cut of this sentence
  applied it to the GLOBAL fixture that pins them. On the global list at `cwd=<home>` with the
  agent dir `<home>/.pi/agent`, pi's subjects are `../../builtin:mcp`, `builtin:mcp` and
  `builtin:mcp`, and MEASURED with pi's own bundled minimatch (v10, unchanged with
  `{dot:true}`) NONE of the four matches ANY subject — pi leaves the builtin ENABLED for all
  four, so that fixture pins four over-blocks by the `_pi_override_spans_parent` abstention,
  and `!../**` additionally over-matches in this module's translator
  (`_pi_override_matches('../**', '../../builtin:mcp')` is `True` where pi is `False`:
  `_glob_to_regex` has no `..`-segment rule). Both are fail-closed; the paragraph that
  claimed `!../**` matched was itself a mis-measurement, in the same direction
  (#14933 round 22, P2). And: a directory needs an entry file
  (`index.ts`/`index.js`, or a `package.json` whose `pi.extensions` resolves); a LOADABLE extensions
  ROOT shadows every subdirectory (pi resolves the directory first and returns early), so a nested
  `mcp-client/` is not credited while `<agentDir>/extensions/index.ts` exists; and a settings entry
  naming a path must resolve to something pi can LOAD — a missing path is skipped, and an existing
  directory with no loader entry in it is skipped too — and an auto-discovered child of an extensions
  root is NOT descended, while a directory the settings NAMES is (pi resolves the former once and
  accepts only `pi.extensions`/`index.ts`/`index.js`) — and NO descent at all: a directory is
  creditable only when the entry sits at its own level, because every child-membership rule pi applies
  (ignore files, dot-named children, `node_modules`, deeper levels) is one this module does not
  reproduce, and getting one wrong credits a loader pi skips. Crediting either alone
  credited a loader with nothing to load, which wrote `.mcp.json` and greened it.
* a PATH-FORM extension (`mcp-client`) is credited only when there is **no override token at all** in
  the settings. One `!`/`+`/`-` token anywhere and `tortoise onboard` targets the BUILT-IN loader
  instead — whose file pi reads unless its own token says otherwise. The install still works, through
  a loader this verifier can prove, and no file is ever written for a loader it only guessed at.
  The cost is a false `loader-ignores-file` DOWN when an unrelated extension is switched off: visible,
  actionable, and incapable of producing a green.
