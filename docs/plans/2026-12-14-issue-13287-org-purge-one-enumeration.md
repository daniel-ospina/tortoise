---
title: "#13287 — one certified enumeration for the org purge (ACL users + graphs)"
type: engineering
domain: platform
doc_status: draft
created: 2026-12-14
subjects.team: epistemic-team
---

<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/13287#issuecomment-7689611605 -->
<!-- plan-review: deferred — this lane carries no `task` tool (fleet brief), so the fresh-context
     verifier round is the harness reviewer at the final head (merge-one.sh), not a plan-time
     dispatch. Not claimed as clean. -->

# #13287 — one certified enumeration for the org purge

**Status:** Draft (pre PLAN-VERIFY)
**Complexity:** standard
**Goal:** a failed ACL-user enumeration can no longer let the org purge delete every graph while
dropping no `tenant_<gid>` ACL user. One enumeration, one failure arm.

## 1. Confirmed problem

`_purge_deleted_orgs_locked`'s Supabase lane runs three statements in sequence —
`_drop_org_acl_users(org_id)` (`tortoise/hosted_api.py:42913`),
`_drop_org_graphs_strict(org_id, …)` (`:42914`), `purge_org_control_plane(cp, org_id)` (`:42915`).
The ACL pass reads `public.graphs` for the org's row ids and drops one `tenant_<row id>` ACL user per
row; its `except` arm (`:42662`–`:42672`) logs "best-effort" and **returns**, so the caller continues.

`query_all` raises on an outage by contract (`tortoise/supabase_control.py:723` — "Failures RAISE …
an outage is not an incomplete result"), so an ordinary 5xx or timeout takes that arm with
`ids == []`. The sibling walk one statement later (`_org_graph_names`) can certify on its own retry,
so the purge then deletes **every** graph and cascades away the rows that named them — and every
`tenant_<gid>` credential of the org is orphaned. After `purge_org_control_plane` nothing can derive
those gids (`tortoise/graph_identity.py:132` composes a name only from an id you already hold), and
the reaper refuses an unresolved graph. The direction is **fail-open**, the opposite of the sibling
read one function up, which refuses the purge.

The REGISTRY lane has the identical shape (`:42703` → `:42704`), which nothing had recorded: the ACL
pass's own docstring claims the Supabase lane is "The ONE site that reaches this read" — false.

**Falsification check** (carried from the research block, one falsifier): if one walk could be
trusted for graph names while being untrustworthy for the row-id set, merging the reads would buy
nothing. It cannot — both lists come from the same rows and the same certificate.

**Confidence:** high (measured, not reasoned: the arm, the caller sequence and the raise contract are
all cited above).

## 2. Alternatives considered

| # | Approach | Verdict |
|---|---|---|
| A | **Return a status the caller refuses on** (issue's interim option 2): `_drop_org_acl_users` returns `False` on a failed enumeration and the purge skips the org | Works, but keeps **two** walks over the same table, so the `complete=False` divergence the issue's own comment measured (ACL walk uncertified, sibling certifies) survives. Rejected: fixes one of the two arms. |
| B | **Drop graphs only for the gids the ACL pass certified** (issue's interim option 3) | On the raise arm the certified set is empty, so a purge would delete *no* graph — the org row survives and is retried forever while the tenant's data stays live past its grace window. Rejected: trades an orphaned credential for a never-erased tenant. |
| C | **One enumeration, both consumers** (issue's preferred fix, chosen) | The gids and the graph names are derived from ONE certified walk; a failure raises, the per-org `except` keeps the org row as the #926 retry anchor, and the next sweep completes. No second read exists, so no two reads can disagree. |

**Adopted: C**, with one refinement over the issue's sketch. The issue proposes deriving the gid from
the namespace (`org_{org_id}_{gid}`). `tortoise/hosted_api.py:42481` already selects **both** `id` and
`namespace` with the same filter/cursor/bounds, and the ACL username is keyed on the **row id**
(`tortoise/acl_graph_users.py:5`, `tortoise/hosted_api.py:22182`), not on the namespace — so taking the
id from the same walk is strictly more faithful to what was minted, and it keeps parity with the
current user list (today's pass drops a user for **every** row of the org, including a row whose
namespace is malformed or foreign, which `_org_graph_names` deliberately refuses to drop as a graph).

## 3. Complexity + domains

`complexity:standard`. Domains: storage/record control-plane, security (credential lifecycle). No
surface change: no MCP tool, no SDK method, no migration.

## 4. Integration Surface Map

| Surface | Layer | Test |
|---|---|---|
| `_purge_deleted_orgs_locked` Supabase lane | integration (fake control plane) | fail-closed + one-walk tests in `tests/test_13205_graph_provision_leak.py` |
| `_purge_deleted_orgs_locked` registry lane | integration (fake registry SDK) | registry fail-closed test, same file |
| `_org_graph_names` / `_drop_org_graphs_strict` | unit | existing tests, unchanged contract |
| `_acl_user_drop_hook` → `drop_acl_user` | live docker lane | `tests/test_acl_graph_users.py::test_team_purge_drops_custom_graph_users` |
| `tools/reap_empty_test_graphs.py:816` (reads the hook's contract) | docs/comment only | n/a |

## 5. Research

Pointer: the `<!-- research: v1 -->` comment on #13287 (comment 7689611605). Decisions it supports:
D-C over A/B (§2), id-keyed rather than namespace-keyed derivation (§2), keep the best-effort-per-DROP
policy (`e2131c6847`) while making the ENUMERATION fail-closed (external finding: `ACL DELUSER` on an
absent user is a 0-reply no-op, so drops are idempotent and need not be fatal).

## 6. Wiring

| Thing | Where | What it does there |
|---|---|---|
| `_drop_org_acl_users` | `_purge_deleted_orgs_locked` (`:42913`), `_purge_registry_org` (`:42703`) | both call sites change to pass the ids from the single walk |
| `_drop_org_acl_users` | `tests/test_13205_graph_provision_leak.py` (4 tests), `tests/test_acl_graph_users.py::test_team_purge_drops_custom_graph_users` | rewritten to the new contract |
| `_org_graph_names` | `_drop_org_graphs_strict`; `_purge_registry_org`; 9 tests | gains an optional pre-computed `rows`; behaviour unchanged when called alone |
| `_drop_org_graphs_strict` | `_purge_deleted_orgs_locked`; `tests/test_13205…` | gains an optional pre-computed `names` so the purge does not walk twice |
| `_org_graph_rows` (new) | `_org_graph_names`, `_purge_deleted_orgs_locked`, `_purge_registry_org` | the ONE enumeration: (id, namespace) pairs, raises on outage or uncertified walk |
| `purge_org_control_plane` | `_purge_deleted_orgs_locked` | unchanged; reachable only after the enumeration certified and the users were dropped |
| `_acl_user_drop_hook` / `drop_acl_user` | `_drop_graph_acl_users` | unchanged seam, called once per enumerated id |

## 7. Implementation steps

1. Add `_org_graph_rows(org_id)` — the single certified `(id, namespace)` enumeration, with the two
   existing refusal messages preserved verbatim (an uncertified walk; a store failure that must not
   become a subset deprovision). Test: existing `_org_graph_names` refusal tests stay green.
2. Rewrite `_org_graph_names` to consume `_org_graph_rows` (optional `rows=`), keeping the ownership
   filter, the legacy spelling and the bind-target-last ordering. Test: the 9 existing tests.
3. Replace `_drop_org_acl_users(org_id)` with `_drop_graph_acl_users(graph_ids)` — no enumeration, no
   exception arm, best-effort per DROP (`e2131c6847`). Test: unit test that every id is dropped and a
   failing drop is swallowed.
4. Supabase lane: enumerate once → drop users from the walk's ids → drop graphs from the walk's names
   → cascade. Registry lane: enumerate once → drop users → node cascade → drop graphs.
   Test: the split-store falsifier (first walk raises, second succeeds) drops nothing and cascades
   nothing; and the happy path drops every page's user and every owned graph.
5. Rewrite the four ACL-arm tests that pin the removed announcements, and the two that call the old
   signature. Record in each docstring what replaced what.

## 8. Rounds

**Rounds:** 0 at plan time — no verifier dispatch available in this lane (fleet brief: no `task`
tool). The fresh-context round is the harness reviewer at the final head; see the PR body.
