---
title: "#9494 / #8719 / #8483 — a long-lived MCP server serves the code it imported at start"
type: evidence
domain: platform
doc_status: live
created: 2026-12-06
subjects.team: epistemic-team
aboutSubjects: Tortoise memory graph, MCP server, code freshness
aboutObjects: "#9494, #8719, #8483, #9538, tortoise/mcp_server.py, tortoise/mcp_selfcheck.py, tortoise/code_freshness.py"
---

# #9494 / #8719 / #8483 — one root, three tickets: a long-lived server serves the code it imported at start

**Verdict (Step 0): ONE root cause, not three.** The three issues were filed by
different sessions from three different angles and were grouped at dispatch as a
hypothesis. The hypothesis holds, and the grouping is not a bundle of three fixes:
there is exactly one mechanism, and the three reports are what it looks like from
three vantage points.

| issue | what it reports | how it maps |
|---|---|---|
| #8483 | the server is spawned per pi session and **outlives code changes** | *why the process is long-lived* — the ambient condition |
| #8719 | a long-running server **holds a stale package**, so graph tools fail with an `ImportError` for a symbol that exists | *what a caller sees* — the symptom |
| #9494 | that staleness is **invisible**, and the error names the wrong thing | *why the symptom is misread* — the missing measurement |

**The mechanism.** A process imports its module graph once. `tortoise.mcp_server`
is never expired (no supervisor, no bounded lifetime — #8483 measured five live
servers, none supervised). A module-level `from .vector_write import …` therefore
holds the bytes that existed at process start. When a later commit adds, renames
or removes a symbol, the *process* keeps serving the old graph while the *repo*
moves on. Any call that reaches the changed symbol raises `ImportError`, which
names a symbol **that exists in the repo**, so the reader is sent into a file that
is correct.

**The one thing that was missing is a measurement of the gap**, and it is the same
gap in all three reports: nothing in the product compared "the code this process
loaded" against "the code on disk".

**What would have falsified the grouping:** two different failure mechanisms — for
instance #8719 being a genuine packaging/import defect, and #9494 being only a bad error
message. Falsification test performed: the symbols named in both reports exist and
import cleanly in a fresh interpreter (`from tortoise.vector_write import
stored_embedding_vector_expr` → OK; `git grep 'def _ledger_record'` → present at
`tortoise/sdk.py`), so neither is a code defect. Both are the process. There is
therefore no second root to split off.

## What was already on `main`, and what was still missing (measured before this PR)

`tortoise/code_freshness.py` landed with #9538 (2026-10-22): a per-module
first-observation baseline of `(mtime_ns, size)`, with content digests so a
byte-identical rewrite is not drift. It reached **two** consumers:

1. `monitoring.metrics()` → `server_code` → `tortoise_health` (PULL);
2. `mcp_server._safe` → a symbol-shaped failure on a measured-stale process is
   answered with the drift + the restart (SYMPTOM-TRIGGERED).

Both require the reader to already be asking, or to already be failing. Measured
on `origin/main` at dispatch:

```console
$ # a measured-stale process answers a NORMAL call
FRESH  meta = {}
STALE  meta = {}
STALE  content says stale? False
```

and `tortoise mcp-status --json` had **no field** that could carry any such fact —
`mcp-status` grades whether the config loads, and it runs in a process that just
started, so its own `code_freshness` baseline is fresh by construction.

So the residual work was, precisely:

- **the PUSH path** — a successful reply said nothing, so a read-path fix stayed
  invisible for the life of the session (#8483's own words);
- **`mcp-status`** — the one command a stuck agent runs could not answer it;
- **tests** — nothing reddened if a stale server answered without saying so.

## The fix (one mechanism, three doors)

| door | shape | why that shape |
|---|---|---|
| `tortoise_health` payload (`server_code`) | `code_freshness.check()` | already on main (#9538); the tool an agent calls first |
| `_meta.tortoise.server_code` on **every successful tool reply** | `code_freshness.stamp()` — `check()`'s dict, reused for ≤ `STAMP_TTL_S` (1 s) | the only PUSH path: no new tool (the surface is frozen at 27/40), no prose in the payload, and `stale: false` is served explicitly so an ABSENT key keeps meaning "this process cannot say". The cadence is the difference from the health door (see the cost note below) |
| `tortoise mcp-status` (`server_code`, `server_code_reason`, `--json`) | one live `tortoise_health` call, read back | the command runs in a fresh process, so it can only learn the SERVER's revision by asking |

One stamp, one shape, three doors: a reader never has to learn a second
vocabulary to ask "is this process serving the repo?".

### After

```text
FRESH  stale = False tracked = 80
STALE  stale = True count = 1
STALE  hint  = STALE PROCESS (not stale code): this server imported tortoise.sdk at
               start and it has changed on disk since …
```

```console
$ tortoise mcp-status           # OK line, stale server
Tortoise MCP: OK: … — ⚠️ SERVER CODE IS STALE: this server is serving the module
graph it imported at start and 2 file(s) changed on disk since (tortoise.sdk,
tortoise.search_engine); restart it so it serves the repo's current code

$ tortoise mcp-status           # OK line, stamp could not be read (scope refusal)
Tortoise MCP: OK: … — server code NOT measured (`tortoise_health` was refused: Key
lacks a graph data scope (graphs:read) for tool tortoise_health. — the stamp needs a
key carrying a graph data scope (`graphs:read` is enough); re-run with one), so this
green says the endpoint answers, not that it serves the repo's code
```

**Cost of the stamp.** `check()` itself = **0.55 ms** for 80 tracked modules on a
laptop, five consecutive runs, and it *stats* those files rather than reading them
(digests are computed only for a mismatched stat, or once for a module whose
baseline digest was never established). That is what `tortoise_health`'s payload
pays, once per probe.

The per-reply door does **not** pay it: `check()` on every successful reply was
measured at **1.695 ms** against `test_mcp_telemetry.py`'s 0.5 ms wrapper budget
and **3.353 ms** against `test_transport_wait_bound.py`'s 1.5 ms seam budget on
CI — it took both standing guards over their limit. The seam therefore calls
`code_freshness.stamp()`, which republishes `check()`'s dict at most once per
`STAMP_TTL_S` (1 s), keyed on when the measurement STARTED so a reader's content
is never older than the TTL. A reply's cost is then a dict copy (~0.001 ms) and
the guards measure **0.02 ms** and **0.08 ms** — see the residual on staleness
below. Bound for the `mcp-status` health call: 20 s, so a wedged server cannot
hang the command that is run to diagnose it.

## The stronger arm — self-healing — is DECLINED, with the mechanism

The brief asked for reload/restart if it can be done without a race. It cannot, and
this is not a preference:

1. **Re-exec on stdio breaks the session worse than the bug.** An MCP stdio server's
   session is established **once per connection** by the client — fastmcp's
   `Client._connect` is documented as "Establish or **reuse** a session connection",
   guarded by a nesting counter, so the handshake is bound to the session, not to a
   request. `os.execv` keeps the pipe fds but not the session state: the client will
   not re-send `initialize`, so after a re-exec **every** subsequent call in that
   session fails, where today only the calls that touch a drifted symbol fail.
2. **The HTTP daemon is shared.** One `tortoise.mcp_server` serves every lane; a
   re-exec drops all in-flight requests and open SSE streams for all of them — a
   fleet-wide disruption to fix one lane's staleness.
3. **`importlib.reload` is not a reload, it is a fork in the object graph.** Measured
   on this tree: after `importlib.reload(tortoise.sdk)`, `old_class is
   sdk.TortoiseSDK` → **False**. Every reference bound earlier — the tool handlers
   registered at import, `isinstance` checks against the module's exception classes,
   with-block caches — keeps pointing at the *old* class. That is a MIXED old/new
   graph, which is strictly worse than a uniformly old one: it makes the failure
   depend on which reference a code path happens to hold.

So the visibility arm is the whole deliverable, and its third part is fixable by the
reader (`restart the MCP server`, named in the `_meta` hint, in the `_safe` error and
on the `mcp-status` line). A supervised/bounded-lifetime server is an architecture
decision with a multi-tenant consequence (#8483 says so itself), so it is left as a
decision on #8483 rather than taken here.

## Tests

`tests/test_code_freshness_9494.py` — **48 tests**, **19** of them added by this
work: 16 by #15440 (8 in the original push; 8 more added by its review rounds, in
the second table below with their own red-before evidence) and 3 more by #15478,
which replaced the per-reply `check()` with `code_freshness.stamp()` (third table).
The count is measured, not remembered:
`grep -c '^def test_\|^async def test_' tests/test_code_freshness_9494.py` —
**48** at the head of #15478.

| test | what it reds on |
|---|---|
| `test_a_stale_process_says_so_on_a_SUCCESSFUL_reply` | a stale process answers a normal call without `stale: true` + the modules + the restart (before: `meta == {}`) |
| `test_a_clean_process_states_fresh_so_absence_stays_unknown` | omitting the stamp on a clean process, which would make "cannot say" indistinguishable from "fresh" |
| `test_a_stale_refusal_keeps_its_message_and_its_meta_exact` | double-disclosing on a refusal (and it pins the wait-bound `meta` contract) |
| `test_mcp_status_surfaces_a_stale_server_on_the_line` | `mcp-status` not asking the server, or asking and not surfacing the answer |
| `test_mcp_status_reads_the_payload_channel_when_meta_is_absent` | dropping the payload channel (blind on every server older than the `_meta` arm) |
| `test_mcp_status_never_greens_a_stamp_it_could_not_read` | the fail-open: "could not ask" reported as fresh |
| `test_mcp_status_says_not_measured_when_the_server_has_no_stamp` | an answering server with no stamp reading as clean |
| `test_the_json_surface_carries_the_stamp_and_its_reason` | the stamp living only in prose, so a script cannot branch on it |

**Red-before proof** — the new tests against a pristine `origin/main` export
(`git archive origin/main`) at `/tmp/wt9494pre`, `PYTHONPATH` pinned to the export
(verified: `tortoise.__file__` resolves there, not to the lane's editable install):

```text
7 failed, 1 passed, 29 deselected
FAILED …::test_a_stale_process_says_so_on_a_SUCCESSFUL_reply
        AssertionError: a successful reply carried no stamp at all
FAILED …::test_a_clean_process_states_fresh_so_absence_stays_unknown
FAILED …::test_mcp_status_surfaces_a_stale_server_on_the_line
FAILED …::test_mcp_status_reads_the_payload_channel_when_meta_is_absent
FAILED …::test_mcp_status_never_greens_a_stamp_it_could_not_read
FAILED …::test_mcp_status_says_not_measured_when_the_server_has_no_stamp
FAILED …::test_the_json_surface_carries_the_stamp_and_its_reason
```

**Added by the review rounds** (each RED at the head that preceded its fix —
`163446b` for the first six, the pre-`ac8ec1b` head for the last two):

| test | what it reds on |
|---|---|
| `test_a_transport_failure_while_reading_the_stamp_is_not_measured` | conflating a transport failure with a tool-level refusal (different mechanisms) |
| `test_a_shapeless_stamp_is_unmeasured_never_fresh` | a shape nobody can read rendering as a plain green with no clause |
| `test_the_stamp_does_not_rebuild_or_re_serialize_the_payload` | rebuilding the envelope instead of mutating it (2.0 ms per call, subclass loss) |
| `test_a_refusal_that_is_not_about_scope_does_not_get_the_scope_remedy` | a scope remedy appended to a refusal whose cause is not scope (a wedged server) |
| `test_the_timeout_sentence_is_reachable_at_all` | an `except TimeoutError` arm the SDK can never reach |
| `test_the_named_stamp_channel_wins_over_a_lookalike_top_level_field` | a heuristic winning over `payload["server_code"]` |
| `test_the_scope_classifier_cannot_drift_from_the_mcp_auth_leads` | the classifier's leads drifting from the producer's constants |
| `test_a_renamed_lead_warns_instead_of_failing_silently` | a stale fallback copy swallowed with no warning |

The one that passes pre-change is `test_a_stale_refusal_keeps_its_message_and_its_meta_exact`
— a SCOPE pin (it must keep passing), not a red proof. Said plainly so it is not
mistaken for coverage of the fix.

**Added by #15478** — the stamp's cadence and its caller isolation. Each is red
under the mutant named in its row — mutation, not reading (the mutants live in that
PR). Where a row quotes a failure message, it is verbatim.

Only ONE of the three reds against real prior code: `12032c91d0` keyed the cache on
the completion time and `9af0649ad3` re-keyed it on the measurement start, so the
aging test fails on that earlier head. The other two encode behaviour that shipped
WITH its guard — the cadence test arrived with the cache it guards, and the
reuse-branch copy shipped in that same commit (what `9af0649ad3` corrected there was
the TEST, which had mutated only the `fresh=True` object) — so their reds exist only
as mutants.

| test | what it reds on |
|---|---|
| `test_the_hot_path_stamp_buys_one_measurement_per_ttl` | `stamp()` measuring per call again — fails with "51 stamps bought 51 measurements", i.e. a file-stat sweep back on the per-call path (and it keeps `check()` exact) |
| `test_the_stamp_ages_from_the_measurement_start_not_its_finish` | keying the cache on when the sweep FINISHED, which serves content up to `TTL + one sweep` old against a promise of `TTL` (driven by a fake clock, so it cannot flake) |
| `test_a_published_stamp_is_not_shared_with_the_next_caller` | handing the cached report itself to a caller, on EITHER arm — the reuse branch (the ~all-traffic path) reds it with "the cached report was mutated by a caller", the `fresh=True` arm with "the `fresh=True` caller was handed the report the cache now holds" |

## Residuals, stated rather than absorbed

1. **No subprocess-level E2E.** The seam tests drive `mcp.call_tool`, which IS
   `_wrapped_call_tool` — the single dispatch point every transport (stdio,
   streamable HTTP, programmatic) funnels through, so one seam covers all of them —
   but no test here *spawns* `python -m tortoise.mcp_server`, connects over stdio and
   mutates `tortoise/sdk.py` under it. That needs a DB lane (every served tool that
   answers something touches the SDK), which this carve-out run does not have.
2. **`mcp-status` reads the stamp with a key carrying a graph data scope** —
   `tortoise_health` is `risk="read"` in the registry (`writes=False`), so
   `graphs:read` suffices (`graphs:write` satisfies it too). A key with NO graph
   scope gets `server_code: null` plus the server's own refusal text and that
   remedy; it is never greened. ⚠️ The first cut of this file claimed the stamp
   needed `graphs:write`, and the PR's "barred by the surface freeze" reasoning
   rested on the same false premise — corrected on review (`tool_registry.py`,
   `risk="read"`, `writes=False`).
3. **`code_freshness`'s own window** (import → first check, documented in its
   docstring by #9538) is unchanged and is not closed here.
4. **The operator remediation #9494 records** (restarting shared servers) is still a
   coordination act, not a code change.
5. **A published stamp may be up to `STAMP_TTL_S` (1 s) old.** The push door
   reuses one measurement per second instead of sweeping per reply, so between
   two replies a file change can go unreported for that long. It is invisible for
   what is being reported (a module changes when a human or git touches the tree,
   not between adjacent calls) and it is what keeps a file-stat sweep off the
   per-call path — but it IS a bound, and it is the price of the two guards
   above. Which doors that bound reaches: `tortoise_health`'s PAYLOAD is an exact
   `check()`, but **`mcp-status` reads `_meta.tortoise.server_code` first**, so it
   reports the same ≤1 s stamp; it falls back to the payload — which would be
   exact — only on a server that predates the stamp.
