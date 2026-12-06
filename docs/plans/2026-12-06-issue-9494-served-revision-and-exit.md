# #9494 — a served revision and an exit for a long-lived `tortoise.mcp_server`

**Issue:** #9494 (consolidated; absorbs #8719, holds #8483 as the separate lifecycle decision)
**Tier:** Standard · **Class:** code · **Plan status:** draft, post-review cycle 1
**Consolidated issue body:** the durable statement (symptoms S1–S9, IN/OUT scope, research mandate,
close condition). This plan implements its §5 (IN) and nothing else.
**In flight:** #15440 (`fix/9494-stale-server-visibility`), **unmerged** — see the precondition in §1.1.

Measured at: HEAD@8af6e1845c377c2f72db7d7be4d31feeb79aa14e on 2026-12-06

---

## 1. Confirmed problem (assertable)

On the documented no-Docker stdio path (`python3 -m tortoise.mcp_server` from a mutable checkout), a
serving process executes the module graph it imported at start, and the product supplies neither **(I)** a
served *revision* that distinguishes two checkouts **(II)** nor an *exit* a single operator can run. The
one measurement that exists is reachable only through vocabulary no agent uses.

**Both halves or neither.**

### 1.1 Precondition and its re-check (not an assumption)

On `8af6e1845c`, `server_code` is on **main** in `monitoring.metrics()` (`:9438`) and asserted by a main
test — it is the **`_meta` stamp and the `mcp-status` fields** that exist only on #15440's branch
(`grep -c server_code`: main `0` in `tortoise/mcp_selfcheck.py`, branch `26`). This plan therefore does not
depend on it:

- **If #15440 has merged at execution time:** Task 1 adds `revision` *inside* the object that PR already
  stamps, and Task 4 extends its `mcp-status` fields. No new `meta["tortoise"]` writer is introduced.
- **If it has not:** the revision still reaches a caller through Task 3 (the health door's `content`),
  which needs no `_meta` at all. Task 4 does not require the branch either (see below).
- **Re-check trigger:** `grep -c 'server_code' tortoise/mcp_selfcheck.py` at the start of Task 4.
  **Owner:** whoever executes the task. If the answer is 0, Task 4 is scoped exactly as written here and
  must not add a `_meta` stamp of its own.

## 2. Scope

**IN** — a revision resolved once and carried on a client-readable payload; the handshake naming Tortoise
(and the revision) instead of the MCP framework, plus the product finally *reading* that slot; reach via a
`content` payload an agent calls, including the one pointer that removes the "wrong stale" collision; an
exit a single operator can run on the stdio path; identified absences (git-less, dirty, unstated dirt,
foreign repo).

**OUT** — supervision / bounded lifetime / spawn-per-call (**#8483**, a decision, deliberately open);
self-healing re-exec/`reload` (measured footgun); `status: degraded` when stale (`monitoring.py:9429-9437`,
deliberate); the graph-write duplicate-manufacture harm; pi never closing the child's stdin; the hosted
surface; `code_freshness`'s import→first-check window; any surface or **tool-description** change (27/40
frozen; description edits re-cut the manifest); rewriting `_MCP_INSTRUCTIONS` (**#15450**).

## 3. Research intake (answered — these are now constraints, not questions)

| # | Question | Answer (verified) |
|---|---|---|
| R1 | Where can a revision come from? | The process's **own tree first** (git-dir walk from `tortoise.__file__`; **verified on this lane**: `.git` here is a *file* → `gitdir: /home/cmux/tortoise/.git/worktrees/C1`, and `rev-parse HEAD` = `8af6e1845c…`), then `TORTOISE_GIT_SHA` (deploy/container), then absent. **Precedence is inverted from the first draft** because an ambient deploy stamp describes a different tree — the same wrong-subject class the plan rejects `importlib.metadata` for (it reports *install* time, and on this editable install reports **no metadata at all**). |
| R2 | Can an inherited env stamp mislead? | Yes. Therefore the object carries **`revision_source`** (closed token: `checkout` / `env`) and **`revision_root`** (a **digest** of the resolved toplevel — never the path: `metrics()` is served to tenants, which is why `code_freshness._display_path` strips absolute paths). |
| R3 | Can `serverInfo.version` carry a revision? | Yes — verified: `FastMCP("tortoise", version="0.2.1+g8af6e1845c37.dirty")._mcp_server.server_info.version == "0.2.1+g8af6e1845c37.dirty"` (the object is an `mcp_types` `Implementation`; assert `.version`, not dict equality). `_coerce_version` stringifies scalars, rejects `bool` and `@`. `title` cannot be used: `FastMCP` rejects it as a removed kwarg. |
| R4 | Where may a reply stamp live? | Only at `_wrapped_call_tool` (`mcp_server.py:3231`), on `status == "ok"`, after `_disclose_graph_resolution` — two suites assert whole-`meta` equality on direct handler calls, four on refusals. |
| R5 | What is model-visible? | **Decisive (issue S9):** `_meta` never reaches the model on pi (the extension forwards only `result.content`), and `instructions` are rendered as the first line truncated to ≤250 chars of a 654-char line. Reach therefore rides **`content`**. |
| R6 | What is the exit per transport? | stdio child → the session's own server (single operator); Docker daemon → `docker compose restart` (shared but single-operator); hosted → nothing (deploy). **And** the serving process's own revision can only be reported by itself — no CLI can introspect another process's child (this is what makes §5 Task 4 a *comparison command*, not a probe). |
| R7 | Would a comparison cross two products? | Yes, on bridge/hosted. Solved by making the comparison take the **served value as an argument** (Task 4) and by gating the *probe* path on a tree digest. |
| R8 | Does `mcp_selfcheck` reach a local stdio server at all? | **No.** `check()` returns `RESOLVES_UNPROBED` for a local stdio entry **before** `probe()` (`mcp_selfcheck.py:4258-4281`), and `probe()` is HTTP-only (`transport="http"`, `mcp_client._client` builds a Streamable HTTP transport). This is why the first draft's exit was unreachable and why Task 4 is redesigned. |

**External (primary sources — rung 2 unavailable on this box, see §10):** `serverInfo` is self-reported and
informational; no spec version defines a change-detection signal, and `server/discover` (2026-07-28) is
unreachable on the pinned `mcp` 2.3.0 (negotiable set tops out at `2025-11-25`). On stdio there is no HTTP
header, so the JSON-RPC payload is the build-stamp analogue. `importlib.reload` forks class identity and
keeps old registry handlers; `execv` destroys other threads and resets signal dispositions. A multi-tenant
recycle is a client-visible reconnect on a 60–300 s drain budget; **stdio cannot be drained at all** (no
session, no resumption — the client must re-send `initialize`).

## 4. Integration surface map

| Boundary | Task | Test layer | Failure modes to cover |
|---|---|---|---|
| `code_freshness.check()` → health payload / `metrics()` / (if merged) the reply stamp | 1 | unit, DB-free | resolver raises · no git · `.git` is a file · foreign repo · dirty · dirt unstated · env stamp for another tree |
| **Tenant-facing** payloads: MCP `tortoise_health` / `graph_overview(section="health")` and `monitoring.serve_health` `/health` | 1, 3 | unit | absolute host path in a reason/source string (the `_display_path` class) · revision readable by a tenant (accepted — it is the point) |
| `initialize` handshake (`serverInfo`) | 2 | unit + the existing stdio entrypoint test | value regresses to the fastmcp version · a client parses the local segment badly |
| health door **`content`** text (both health doors, incl. the `section="stale"` pointer) | 3 | unit on the rendered payload | revision absent · assertion passes on `""`/`None` · payload growth on a hot path |
| `mcp-status` (+ `--json`, `--served`) | 4 | unit with a fake client + one CLI run | false stale on a foreign tree · absent stamp read as fresh · new exit code colliding with abstention · the health call's bound |
| Upgrade docs (per transport) | 5 | markdownlint + link check (**format only**) + the manual diff read (R8 in §8) | instruction wrong on one transport · "restart" that is a coordination act |
| Surface freeze | 6 | `surface-target-check.py`, `surface_manifest.py check`, `ci_selection --integrity` | Δ≠0 · description edit forcing a manifest re-cut |

## 5. Tasks

### Task 0 — One identity vocabulary, shared (do this first)

**Intent:** three surfaces would otherwise hold the same fact under two names — `hosted_api`'s
`commit_sha`/`build_identified`/`build_identified_reason` and a new `revision`/`revision_identified`/
`revision_reason`. **Acceptance:** a new `tortoise/build_provenance.py` owns the sha normalisation, the
dirty **tri-state**, and the **closed reason set** — `no_commit_stamp`, `commit_stamp_not_a_sha`,
`tree_dirty`, `tree_dirt_unstated`, `revision_unresolvable`, `revision_foreign_repo` — with precedence
stated and read through `env_truthy`'s `TRUTHY`/`FALSY` (never a local `== "1"` map; the comment at
`hosted_api.py:10110-10117` records that bug). **Precedence, stated:** identified → reason `None`; a value that is not a sha →
`commit_stamp_not_a_sha`; nothing → `no_commit_stamp` (env source) or `revision_unresolvable` (checkout source); a present value that
is not sha-shaped → `commit_stamp_not_a_sha` (whichever source produced it — one token, both sources; **the
source is carried by `revision_source`, not by prose in the reason**, so `revision_reason` stays a bare
closed-set token); a toplevel that does
not contain the package root → `revision_foreign_repo`; dirty → `tree_dirty`; a stamp with no dirty flag →
`tree_dirt_unstated`. The shared helper is **normalisation + vocabulary only**: source precedence stays with
each caller (hosted is env-only; `code_freshness` is own-tree-then-env), which is what keeps
`hosted_api._build_identity()` behaviour-unchanged when it calls it — guarded by the existing
`tests/test_health_build_identity_10447.py` (which also pins
`/v1/version` to exactly `{version, commit_sha}` — **do not add a key there**). **Files:** create
`tortoise/build_provenance.py`; modify `tortoise/hosted_api.py`; test `tests/test_health_build_identity_10447.py`
(unchanged assertions must stay green).
**Why it is first:** every later task consumes this one vocabulary, and doing it after Task 1 guarantees
two dialects.

### Task 1 — `code_freshness` carries the revision

**Intent:** give the object that already measures drift an identity, so every door that carries
`server_code` carries it too. **Acceptance:** `check()` returns `revision` (str|None),
`revision_identified` (bool), `revision_reason` (str|None), `revision_source` (`checkout`|`env`|None),
`revision_root` (a **short digest** of the resolved toplevel, never a path). The resolver is **resolved at import, not on first use** — and
the module already has the hook: `observe()` runs at import (`code_freshness.py:504`) and its docstring
says the entrypoints baseline "at startup rather than at the first health call" (`:190-195`). Resolving
lazily would be a false identity in the issue's own scenario: after `git pull && pip install -e .` under a
live server, the first health call would resolve the **new** HEAD and publish it as the served revision —
and Task 2 could not embed it, because `FastMCP(version=…)` is constructed at import.
**Test seam:** `_resolve(root: Path | None = None)`, whose cache entry is cleared by `_reset_for_tests()`;
an explicit `root` overrides the cache, so one test process can exercise several trees. **Dirty contract (adopt the existing precedent):**
`revision` keeps the sha **even when dirty**; `revision_identified` is `false` and
`revision_reason` is `tree_dirty` (or `tree_dirt_unstated` when an env stamp arrives with no dirty flag) —
so a dirty tree is never reported as the commit it names, and Task 2 can still render `+g<sha>.dirty`.
A `.git` whose toplevel does not contain the package root yields `revision_foreign_repo` (no value usable
for a comparison). **Files:** modify `tortoise/code_freshness.py`; test `tests/test_code_freshness_9494.py`
(registered, DB-free: `TORTOISE_TEST_CARVE_OUT=1 uv run pytest` → 29 passed, ~9 s).
**Test method:** reuse the `tests/test_health_build_identity_10447.py::_git_env()` pattern that strips every
`GIT_*` var and redirects global config — a fixture `git init` inside a lane's own repo is a known hazard.
Never assert a lane sha; assert against `git rev-parse HEAD` read **from the fixture's own repo**.

### Task 2 — The handshake names Tortoise and the revision

**Intent:** stop the one slot every MCP client reads from advertising another product. **Acceptance:**
`FastMCP(..., version=…)` at `tortoise/mcp_server.py:161` (the only construction site; `create_http_app`
mounts the same instance) yields `serverInfo.version` = `<tortoise.__version__>+g<sha12>[.dirty]`, or the
bare version when no revision resolves; the embedded sha is **the same value** `check()["revision"]`
reports for that process (assert both in one test — they must not diverge); it never equals the fastmcp
package version. **Files:** modify `tortoise/mcp_server.py`; test `tests/test_code_freshness_9494.py` plus
an extension of the existing wire test `tests/test_mcp_server.py::TestStdioEntrypointToolRegistration::
test_stdio_entrypoint_serves_full_registry` (spawns the real entrypoint, sends `initialize`, asserts
`serverInfo` — **DB-free**, 4.7 s measured), where the presence assertion becomes a value assertion.
**Note:** this increment discharges nothing on its own (§8 of the issue) — it is here because a slot that
names the wrong product is a defect in its own right.

### Task 3 — Reach on `content`, and the "wrong stale" pointer

**Intent:** make the measurement findable by the vocabulary an agent uses. Two parts, because one of them
costs a human step.

**3a — the health payload (no manifest re-cut).** The rendered `content` of
`tortoise_graph_overview(section="health")` carries the served revision (or its identified absence).
Assertions are **shape-checked**, not substring: `re.fullmatch(r"[0-9a-f]{7,40}", revision)` for the present
case, and a distinct assertion for the identified-absence text (a `"" in text` assertion is a tautology,
and a `None` rendered as `"None"` must fail). `metrics()`'s docstring gains `server_code` (it omits it
today — verified at `monitoring.py:9079-9091`); a docstring lives in a *callee's* code object, so no served
handler's `served_from` moves. **No renderer is expected:** the door returns `metrics()`'s dict and FastMCP
serialises it, so an implementer adding prose to a per-call payload is out of scope.

**3b — the "wrong stale" pointer (requires a human manifest re-cut — declared, not smuggled).**
`tortoise_graph_overview(section="stale")` is graph/point staleness, and it is where an agent asking "is
anything stale?" lands. The pointer must be added **inside `tortoise_stale()`** (`mcp_server.py:7867`
dispatches to it) so **both** arms carry it — `tests/test_orient_direct_consolidation.py:318-324` asserts
the `overview(section="stale")` payload equals `tortoise_stale()`'s, so a one-arm edit reds it. Because
`served_from` is the **code-object digest of the served handler** (`tools/surface_manifest.py:127,270`),
editing that function moves its manifest row, and `surface_manifest.py check` reds until a human runs the
sanctioned `cut` (documented as "run by a human, once, with an explicit --commit"). This is a payload-text
change, **not** a tool/method addition — the 27/40 count is untouched — and it is the only way to fix S7's
second half without editing a tool description (forbidden). Cost: one human re-cut, sequenced after 3a so it
is one reviewable commit.

**Files:** modify `tortoise/monitoring.py` (docstring), `tortoise/mcp_server.py` (`tortoise_stale`);
tests: the same file plus `tests/test_orient_direct_consolidation.py`. **Constraint:** no tool
**description** edit.

### Task 4 — The exit: a comparison a single operator (or agent) can run

**Intent:** an exit reachable on the transport the issue is about — and honest about what a CLI cannot do.
**Design (this is the fix for review cycle 1's P0):** no CLI can introspect another process's stdio child
(R8), and spawning a fresh one would prove only that the command works. So the *served* value comes from
the party that has it, and one command compares it:

- `tortoise mcp-status --served <rev> [--checkout <dir>]` compares a supplied served revision against the
  named checkout's `HEAD` (default: the checkout the CLI resolves from the package/cwd — its **own** flag,
  **not** `--dir`, which already means "project dir holding the harness config" and whose value can
  legitimately not be a checkout at all), normalising to one common length —
  `n = min(12, len(served), len(head))`, applied to **both** sides, because a 7-char `TORTOISE_GIT_SHA` is
  legal and must not read as stale. It exits **4** (see the matrix) with the transport-scoped remedy when
  they differ, and **3 — never 0** — when the served value is not itself an identity
  (`revision_identified: false`: dirty, dirt-unstated, foreign): "the revisions are equal" must not be
  reported green for a value the server declines to call an identity.
- `tortoise mcp-status` **without** `--served` keeps its current contract exactly. For a local stdio entry
  it continues to return `RESOLVES_UNPROBED` (`mcp_selfcheck.py:4258-4281`) — **and that verdict's `fix`
  gains the fixable third part**: "ask the server itself: `tortoise_graph_overview(section=\"health\")` →
  `server_code.revision`, then `tortoise mcp-status --served <that>`". For a bridge/hosted entry the probe
  path may read the stamp, but it must **not** emit a stale verdict (the served tree is the remote build's);
  it reports the revision + its reason and abstains.
- `mcp-status --json` gains the three fields the comparison needs (`server_code.revision`,
  `revision_root`, `revision_reason`), and the served value it reports is labelled with its provenance
  token so a script never has to parse prose.

**Mechanism (decided — the outcome alone is not enough):** a new `STALE_CODE` status; `Verdict.exit_code`
maps it to **4** (its body currently returns only 0/1/3, `mcp_selfcheck.py:1538-1546`); `Verdict.line()` gets
a head that is neither `OK`, `UNVERIFIED` nor `DOWN` (its body renders any non-ok, non-abstention status as
DOWN, `:1552-1560`); `_cmd_mcp_status` returns that code **and** publishes it in `--json.exit_code`, so the
machine-readable and process codes agree — an early `return 4` would leave `--json` saying 3, which is the
exact 3-vs-4 confusion the `OVERRIDES` line exists to prevent.

**Exit matrix — decided here, because "3" was overloaded in the first draft** (`Verdict.exit_code`
produces `3` for `ABSTENTION_CLASSES`, documented as "never a pass"; a *measured negative* is not an
abstention):

| outcome | exit | note |
|---|---|---|
| loadable (no `--served`), or `--served` agrees | **0** | unchanged |
| down | **1** | unchanged |
| could not measure (no stamp, unusable `--served`, probe refused) | **3** | unchanged, and never green |
| **measured stale** (`--served` ≠ named checkout's `HEAD`) | **4** | **new**; `--json` carries `server_code.revision`, `revision_root`, `revision_reason` |

> **OVERRIDES:** the 0/1/3 exit-code contract — a measured-stale verdict gets **4** instead of reusing 3,
> because mapping "I could not check" and "I checked: it is stale" to one integer makes every script that
> gates on the code unable to tell them apart. The issue's §8 is updated to match.

**Acceptance:** all four arms asserted with a fake client (no DB, no server); one CLI run showing a stale
comparison producing **4 with `--json.exit_code` also 4** plus the remedy; the unidentified-served arm
producing **3**; a "config dir ≠ checkout" case for `--checkout`; the stdio `RESOLVES_UNPROBED` `fix` string
containing the three-part path. **Files:** modify `tortoise/mcp_selfcheck.py` (capture
`initialize.serverInfo` on the path that already has a session; the status, `exit_code`, `line()`, the `fix`
text), `tortoise/__main__.py`; test `tests/test_mcp_selfcheck.py` + `tests/test_code_freshness_9494.py`.

### Task 5 — The documented restart step, scoped per transport

**Acceptance:** `docs/quickstart-selfhosted.md`'s Upgrading section gains a restart step for the **stdio**
server (restart your session's MCP server — no coordination) and states the Docker path
(`docker compose restart`) and hosted (nothing) — and does not claim a global restart is safe (#8483).
`docs/infra-runbook.md`'s existing config-restart line is cross-referenced, not duplicated.
**Files:** modify the two docs. **No dependency** — runnable in parallel with Tasks 0–4.

### Task 6 — Freeze, registration, docs checks

**Acceptance:** `tools/surface-target-check.py` → 27/27, 40/40, Δ+0; `tools/surface_manifest.py check` →
**green after Task 3b's declared human re-cut** (the `tortoise_stale` row moves because `served_from` is that
handler's code-object digest) and no **description** row changed; `tools/ci_selection.py --integrity` → green; no new test file
(everything lands in the two already-registered homes), so no `config/ci-surfaces.yml` edit; markdownlint
(`.markdownlint-cli2.jsonc`) and the link check green on the two touched docs (MD040 on a new fenced block
and MD018 on a line starting `#` are the two failures the `docs` job has actually produced).

## 6. Testing strategy

One test per behaviour, at the largest sensible grain:

1. **identity** — two tests, and only the second one is the discriminator:
   - *two trees*: two resolutions over two different fixture trees (after `_reset_for_tests()`) report
     different revisions, each matching its own repo's `HEAD`. This is a unit test of the resolver.
   - **the discriminator (child process, because an in-process test cannot be one):** (0) `git init` a
     throwaway tree that contains the **working** `tortoise/` package (a copy, not a clone of `HEAD` — the
     diff under test is uncommitted, and a clone would hand the child the old `code_freshness`) and commit
     once, so `<pre-commit sha>` exists *before* the import; (i) spawn ONE child there that imports
     `tortoise.code_freshness`; (ii) the child makes a second commit **in its own root** (identity from
     `git -c user.name=… -c user.email=…`, because the mandated `_git_env()` strips every `GIT_*` var and
     blanks the global config — a bare `git commit` dies "Author identity unknown"); (iii) it prints
     `check()["revision"]` and its own `git rev-parse HEAD`; (iv) assert
     `revision == <pre-commit sha> != HEAD`, behind the `is_relative_to(<root>)` origin guard the existing
     helper uses (`test_code_freshness_9494.py:104`) so a mis-import fails closed **and legibly**. That reds under "lazy on first use" and is green under
     "resolved at import". ⛔ An in-process variant does **not** discriminate — `_resolve(root=…)` seeds the
     very cache `check()` reads, and the existing helper's own docstring says so: *"in-process, a test has
     already imported half the package, so it cannot distinguish 'observed at import' from 'observed by the
     first `check()`'"* (`test_code_freshness_9494.py:78-104`).
   - *spawned identity changes across trees*: spawn the entrypoint in a throwaway checkout, assert the
     reported identity is that checkout's `HEAD`, bump a commit, respawn, assert it **changes** (the shape
     issue §8(I) asks for; reuse the helper's pattern but scope it to the throwaway checkout, since the
     existing one asserts the child imported `_ROOT`).

2. **the handshake is not the framework's** — one unit value assertion + the extension of the existing
   stdio wire test; both must fail if `version=` is dropped.
3. **reach** — the health `content` carries a sha-shaped value; the absence branch is asserted separately;
   the `stale` section carries the pointer. A `_meta`-only carrier must fail this test.
4. **exit** — the four rows of the exit matrix, plus prefix normalisation (7-char fixture), plus
   "foreign tree abstains rather than comparing".
5. **absences** — git-less, dirty, dirt-unstated, foreign repo: one assertion each, each naming its reason.

**Not tests, stated so they are not mistaken for coverage:** an unaided model discovering the stamp (needs
a stdio server + a live session — §8 residual); the multi-client population (#8483).

## 7. Verification plan

- **DB-free (runnable on any box):** `TORTOISE_TEST_CARVE_OUT=1 uv run pytest
  tests/test_code_freshness_9494.py tests/test_mcp_selfcheck.py -q`. Neither stem is in
  `config/ci-surfaces.yml`'s `carve_out:` list — the env var only bypasses the session-level
  `TORTOISE_DB_URI` requirement, and both files are DB-free by construction. Measured for the first:
  **29 passed in 8.5 s**.
- **Needs a lane** (`test_mcp_server.py` is DB-backed and not in the carve-out):
  `uv run python tools/test_lane.py run -- tests/test_mcp_server.py -q`.
- **Freeze + registration:** the three Task 6 commands.
- **Docs:** markdownlint + link check on the two changed docs.
- Evidenced via `uv run python tools/worktree_report.py run --cmd '<the command>'` so a suite result is
  recorded, not asserted.

## 8. Review Scope Contract

**Class:** code. **Threat classes:** `(not adversarial)` — no gate, argv/path resolution or merge path is
touched; the one path-shaped input (the git-dir walk) is read-only and every failure of it is an
*identified absence*.

**Risk surface — each with the check that catches it:**

- **R1** the revision is a constant a human can edit, or drifts from the tree it names → Task 1's
  dirty/unstated/foreign assertions + the resolver-once assertion.
- **R2** the handshake regresses to the fastmcp version, or the embedded sha diverges from `check()`'s →
  Task 2's two assertions (one of them the existing stdio wire test).
- **R3** reach rides `_meta`, which the model never sees → Task 3's `content` assertion fails a `_meta`-only
  carrier by construction.
- **R4** a false "stale" from comparing two products → the foreign-tree arm + `--served`'s explicit
  checkout argument.
- **R5** "cannot say" reads as "fresh" → the exit-3 arm + `--json` provenance; never green.
- **R6** the reply stamp lands where it loses a sibling key → the four refusal suites and two
  direct-handler suites; the stamp lives at the seam (only relevant if #15440 has merged).
- **R7** the surface grows or a description is edited → Task 6.
- **R8** doc advice unsafe on one transport → Task 5's per-transport scoping, verified by **reading the
  diff** (no automated test can see "wrong for this transport"; stated so it is not imagined covered).

**Out of scope — must NOT be raised:** pre-existing defects outside the diff; style/prose preference with no
behaviour change; the architectures declined in §2; incidental test/fixture shape;
`_MCP_INSTRUCTIONS` (#15450); the lifecycle decision (#8483).

## 9. Decisions and rejected alternatives

- **Chosen:** identity in the freshness object (a shared vocabulary, §Task 0) **plus** the handshake slot
  filled and read, and the exit as an explicit comparison command + a per-transport documented restart.
- **Rejected — bounded lifetime / supervision (exit-first).** Better on durability; its default is an
  outage mode (an expiry a client does not recover from), and the precondition (does pi respawn a dead
  stdio child?) is unverified. Its read-only half is adopted (the comparison command). Home: **#8483**.
- **Rejected — build-time stamp (`setuptools_scm`, PEP 610, baked metadata).** No package metadata exists
  for this editable install, and where it does it describes *install* time, not the loaded process's code.
- **Deferred — digest of the loaded module graph.** The only variant that answers identity for a git-less
  install. `observe(deep=True)` already hashes the boot graph (`code_freshness.py:189-235`), so the digest
  is a derivation, not new work; what is missing is the "same tree as mine?" story. **Re-check trigger:** the
  first git-less install that reports a stale server. Owner: whoever fields that report.
- **Deliberate residual — `status` stays `ok` beside a stale code reading** (`monitoring.py:9429-9437`:
  "degrading here would turn an observability gap into a load-balancer outage"). Recorded so it is not
  later "fixed".

## 10. Residuals and environment notes

1. An unaided model discovering the stamp is **unmeasured** (no stdio server here).
2. A client that semver-parses `serverInfo.version` could dislike a PEP 440 local segment. Mitigation is
   cheap and reversible: drop the segment and keep the revision in the payload only.
3. The multi-client population (S1–S3) is inherited from the reporters' macOS checkouts.
4. **Rung 2 (`web_search`) is unavailable on this box:** `PERPLEXITY_API_KEY` is set in `~/.keys.env` but
   not exported into pi's env, and `AGENT_INFRA_PATH` is unset — box-wide, a config defect. External
   research above was taken by rung 3 (`web_fetch` of primary specifications).
5. `--emit` stamps the tree you stand in. This plan's line names `8af6e1845c` (verified to contain
   `origin/main`); the reporters' measurements are attributed in prose and never quoted in the parseable
   form (the parser is fence-blind; a quoted line makes the body `AMBIGUOUS_PROVENANCE`).
6. Task 4's `--served` design means the exit depends on the **operator being told where to read the served
   value** — hence the `unprobed` `fix` text in Task 4. If an agent cannot reach the health door (no data
   scope on its key), that is a documented "not measured" arm (exit 3), not a silent pass. And `--served` is **only** a sha
comparison: it returns 3, never 0, for a served value the server itself marks unidentified.
