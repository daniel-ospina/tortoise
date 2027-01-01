# tests/test_markers.py — epic #1647 Task 7 SKELETON
"""Epic #1647 Task 7 Step 5 skeleton: the namespace/select_graph census
guards + routing tables.

Task 5 (#1667) APPENDS the marker-semantics tests (embedded_only marker skip
+ stem-registry tests) to this file — do not move the guards; the marker
tests append below.

Guards (the census's executable form — cycle-5 P1-5 / cycle-6 P2-10/P2-15):
  test_namespace_literals_guard_passing_or_routed
      grep every namespace="..." literal inside TortoiseSDK(/_make_sdk(/
      sdk_factory( call blocks in NON-allowlist (migrated) test files; each
      must be guard-passing (test_/tortoise_test/test- — the hyphenated
      family is SDK-normalized, sdk.py) OR listed in ROUTED_NAMESPACES.
      A new non-test literal in a migrated file reds.
  test_select_graph_literals_guard_passing_or_routed
      grep every select_graph("team_*/"registry_*") literal (plain + f-string)
      in migrated files; each must be ROUTED through the per-test seam,
      DECLARED read-only/unit-mock/endpoint-constrained/test-constructed, or a
      projection-constructed name. A new un-routed WRITE site reds.
"""
from __future__ import annotations

import ast
import contextlib
import io
import re
import tokenize
from pathlib import Path

import pytest

_TESTS_ROOT = Path(__file__).resolve().parent

# ── ROUTED_NAMESPACES (cycle-5 P1-5 + cycle-6 P2-15) ────────────────────────
# dict[file, dict[literal, disposition]]. Dispositions:
#   "prod-coupled"     — the literal is the canonical namespace PROD code
#                        resolves (quota.py/metering.py/hosted_api.py
#                        `_make_sdk(namespace="registry")`, org_graph_name).
#                        Renaming would break the seed→resolution coupling
#                        (VERIFIED this task: the rename makes the test's
#                        seed land on a verbatim test_* graph while prod
#                        resolves registry_tortoise — quota test went red).
#                        On the server lane the redirect's per-path
#                        derivation isolates these db_path-bound constructions
#                        per test (cycle-7 P2-6) — the shared-graph hazard is
#                        closed by derivation, not rename (documented
#                        divergence from the plan's blanket-rename wording).
#   "team-identity"    — the literal is a TEAM id consumed by prod flows
#                        (provision hooks, /v1/packs, backfill script, MCP
#                        handler contextvars) — the id IS the namespace; a
#                        rename breaks the contextvar/prod coupling.
#   "assertion"        — the test ASSERTS the SDK's namespace→graph mapping
#                        (test_namespace_uri_mode, test_sdk_legacy_coverage);
#                        the literal must stay byte-for-byte.
# The swept (renamed) sites are the test_-prefixed literals/constants the
# guard passes on their own — the table documents the residual declarations.
ROUTED_NAMESPACES: dict[str, dict[str, str]] = {
    # #10180: `_registry_with_bound_and_wide_keys` builds a REAL embedded
    # registry (`TortoiseSDK(db_path=..., namespace="registry")`) because the
    # behaviour under test is `get_current_org`'s REGISTRY branch: the test
    # mints an org, a custom graph and the two key shapes, then drives the real
    # auth dependency so the publish decision is measured rather than read. The
    # literal IS the namespace that branch resolves in production, so a `test_*`
    # rename would seed a graph the resolver never reads and the test would pass
    # over nothing — the `prod-coupled` class exactly like test_github_connect /
    # test_9664_capstone_connector_to_record above. The db_path is tmp_path-bound
    # (`TORTOISE_DB_PATH` per test), so the shared-graph hazard is closed by the
    # redirect's per-path derivation, not by a rename.
    # MEASURED: without this row the literal reds
    # `test_namespace_literals_guard_passing_or_routed` on the `test-slow (e)`
    # shard, which is how it was found (the module landed in `516af8e42`).
    "test_10180_promote_default_graph.py": {"registry": "prod-coupled"},
    # #14593: `_seed_registry` (tests/test_14592_read_parity.py) builds a REAL
    # embedded registry (`ha._make_sdk(namespace="registry")`) because every route
    # in that module resolves its org through `get_current_org`'s REGISTRY branch
    # — an org that exists nowhere is refused before any read, so the fixture has
    # to mint the Team row in the store the resolver actually opens. The literal IS
    # the namespace that branch resolves in production, so a `test_*` rename would
    # seed a graph the resolver never reads and every route would 403/500 over
    # nothing — the same `prod-coupled` class as the row above. The db_path is
    # tmp_path-bound (`TORTOISE_DB_PATH` per test), so the shared-graph hazard is
    # closed by the redirect's per-path derivation, not by a rename.
    "test_14592_read_parity.py": {"registry": "prod-coupled"},
    # #14919: `test_the_route_works_in_the_registry_lane_without_a_record_tenant`
    # builds a REAL embedded registry (`ha._make_sdk(namespace="registry")`) because
    # self-host has no `public.graphs` row for the ingest route to file under — the
    # behaviour under test IS which tenant the route binds (None), and the graph it
    # writes is the one `hosted_api._make_sdk(namespace="registry")` resolves. The
    # literal IS the namespace PROD code resolves, so a `test_*` rename would seed a
    # graph the resolver never reads and the route would 404 before the write it
    # measures — the `prod-coupled` class exactly like the #14593 row above. The
    # graph id is minted per run and the DB is `tmp_path`-bound, so the shared-graph
    # hazard is closed by the redirect's per-path derivation, not by a rename.
    # MEASURED: without this row the literal reds
    # `test_namespace_literals_guard_passing_or_routed` on the `test-slow (a)` shard
    # (`test_14919_rest_ingest.py:556: namespace="registry"`).
    "test_14919_rest_ingest.py": {"registry": "prod-coupled"},
    # #16154: the authenticated HTTP/MCP/REST test builds a real embedded
    # registry (`TortoiseSDK(db_path=db_path, namespace="registry")`) because
    # `hosted_api.get_current_org` resolves API keys through
    # `_make_sdk(namespace="registry")`; the literal IS the namespace PROD code
    # resolves, so a `test_*` rename would mint keys the resolver never reads.
    # The db_path is `tmp_path`-bound, closing the shared-graph hazard by the
    # per-path redirect, not a rename. Without this row the literal reds
    # `test_namespace_literals_guard_passing_or_routed` on `test-slow (a)`.
    "test_16154_empty_issue_lookup.py": {"registry": "prod-coupled"},
    # #17317: the asymmetric auth/MCP enforcement tests build real embedded
    # registries (`TortoiseSDK(..., namespace="registry")`) so key resolution
    # and graph seeding hit the graph prod resolves; each test pins its own
    # tmp_path db, so the per-path redirect isolates the shared graph.
    "test_17317_asymmetric_enforcement.py": {"registry": "prod-coupled"},
    # #10015 row 28: the account-read fixtures build a REAL embedded registry
    # (`TortoiseSDK(db_path=..., namespace="registry")`) because the behaviour
    # under test is `quota.resolve_org_limits`' REGISTRY resolution — the
    # resolver calls `_make_sdk(namespace="registry")` (TORTOISE_DB_URI /
    # TORTOISE_DB_PATH), never the caller's handle, so the test points the
    # resolver and its own SDK at ONE store and uses that same namespace. The
    # literal IS the namespace PROD code resolves: a `test_*` rename would seed
    # a graph the resolver never reads and the test would pass over nothing —
    # the `prod-coupled` class exactly like test_10180 / test_github_connect /
    # test_9664_capstone_connector_to_record above. The db_path is
    # tmp_path-bound (`TORTOISE_DB_PATH` per test), so the shared-graph hazard
    # is closed by the redirect's per-path derivation, not by a rename.
    # MEASURED: without this row the four literals red
    # `test_namespace_literals_guard_passing_or_routed` on the `test-slow (a)`
    # shard at lines 41/50/249/258, which is how it was found.
    "test_10015_organisation_account.py": {"registry": "prod-coupled"},
    # #8694: the cascade file builds a REAL embedded registry
    # (`TortoiseSDK(db_path=..., namespace="registry")`) because the behaviour under
    # test IS the delegated-key lineage: it mints a parent, mints a child of it,
    # revokes the parent and then drives the registry door (`_apikey_verify` /
    # `get_current_org` / `DELETE /v1/team/keys`) to measure what the child can still
    # reach. The chain lives in `created_by_key_id`, so the keys must sit in the SAME
    # namespace the registry lane resolves in production — `hosted_api._make_sdk(
    # namespace="registry")` — or the test seeds a graph nothing reads and passes over
    # nothing. The `prod-coupled` class, same shape as the #10180 row above; the org and
    # key ids are run-unique and the DB is `tmp_path`-bound, so the shared-graph hazard
    # is closed by the redirect's per-path derivation rather than by a rename.
    "test_key_revocation_cascade_8694.py": {"registry": "prod-coupled"},
    # #12943: the MCP-door test provisions the `:Team` node the MCP lane's quota
    # resolution reads. It MUST be the `registry` namespace: the tool refuses
    # `Team '<id>' not found in registry` before any SDK is built, and the graph
    # that check reads is the one `hosted_api._make_sdk(namespace="registry")`
    # resolves — so a `test_*` rename would seed a graph the resolver never reads
    # and the test would pass over nothing without reaching the store it measures.
    # The `prod-coupled` class exactly, same shape as
    # test_cross_tenant_read_isolation.py's registry control-plane seeding. The
    # seeded id is run-unique, so nothing collides.
    "test_12943_cache_leg.py": {"registry": "prod-coupled",
                            # #12943: `test_an_org_level_graph_name_is_SILENT_and_that_is_
                            # DELIBERATE` constructs `_make_sdk(namespace="orgA")` and ASSERTS
                            # `sdk._cache_graph_name() == "org_orgA"` — the SDK's
                            # namespace→graph mapping itself, so the literal must stay
                            # byte-for-byte (the `assertion` class, like
                            # test_namespace_uri_mode's rows). Renaming it to `test_orgA`
                            # would rewrite the very derivation the test pins. The DB is
                            # `tmp_path`-bound, so the shared-graph hazard is closed by the
                            # redirect's per-path derivation, not by a rename.
                            "orgA": "assertion"},
    # #13110: the SAME shape as #12943 above — this module's `_seed_registry`
    # helper provisions the `:Team` node the MCP lane's quota resolution reads
    # (`_make_sdk(namespace="registry")._get_registry()`), so the literal IS the
    # namespace PROD code resolves (`quota`/`hosted_api` resolve `registry`). A
    # `test_*` rename would seed a graph the resolver never reads, and the three
    # MCP create doors in that suite would then be refused `Team '<id>' not found
    # in registry` before reaching the write they measure — the `prod-coupled`
    # class exactly. The seeded id is run-unique, so nothing collides.
    # MEASURED: without this row the literal reds
    # `test_namespace_literals_guard_passing_or_routed` on the `test-slow (c)`
    # shard, which is how it was found (the module landed without the row).
    "test_13110_goalstate_doors.py": {"registry": "prod-coupled"},
    # The seed helper does `_make_sdk(namespace="registry")._get_registry()
    # .query(CREATE :Team ...)` — i.e. it seeds a Team through the CANONICAL
    # namespace PROD code resolves, the same `prod-coupled` class as the
    # test_agent_signup / test_dr_endpoints / test_billing entries below.
    "test_github_connect.py": {"registry": "prod-coupled"},
    # #9664 capstone connector (the ChatGPT onboarding journey): the test builds
    # the REAL HTTP app against `TortoiseSDK(namespace="registry")` so the
    # tenancy resolver and the record seam read the SAME control-plane namespace
    # production resolves — the literal IS the namespace PROD code resolves, the
    # `prod-coupled` class exactly like test_github_connect above. A `test_*`
    # rename would seed a different graph than the code under test reads. The
    # module landed without this declaration, which reds this gate on `main`
    # (measured 2026-10-24, the `test-slow (c)` shard).
    # ONE entry, not two: the dedupe that removed the duplicate key must keep a
    # declaration, because the literal is still in the module (#9895 review).
    "test_9664_capstone_connector_to_record.py": {"registry": "prod-coupled"},
    # #9066: every `namespace="registry"` site in this module seeds or edits the
    # Team control-plane row the production resolver reads (`resolve_org_limits`,
    # hosted quota gates, `get_current_org`'s REGISTRY branch via
    # `_make_sdk(namespace="registry")`). The literal IS the namespace PROD code
    # resolves, so a `test_*` rename would seed a graph the resolver never reads
    # and the quota/onboarding assertions would pass over nothing — the
    # `prod-coupled` class. Every DB is `tmp_path`-bound, so the shared-graph
    # hazard is closed by the redirect's per-path derivation, not by a rename.
    # MEASURED: without this row the module's `registry` literals red
    # `test_namespace_literals_guard_passing_or_routed`.
    "test_1843_github_issue_extraction.py": {"registry": "prod-coupled"},
    # #9066: these literals are reused by two tests in the module, and a
    # `test_*` rename is honored verbatim by the URI redirect, collapsing both
    # tests onto ONE server graph (the divergence documented at
    # test_index_surfacing.py below). Keeping
    # the non-test literal preserves the redirect's per-path derivation, since
    # each test's `tmp_path` db path differs.
    "test_website_seed.py": {"org-target": "redirect-derived per-path",
                            "org-route": "redirect-derived per-path"},
    # #9066: `_seed_established_spine_graph` is reused by five tests; same
    # per-path redirect derivation as test_website_seed above.
    "test_w3a_business_spine_ui.py": {"w3a_spine": "redirect-derived per-path"},
    # #17659/#17694: `_open(tmp_path)` is reused across 100+ tests; keeping the
    # non-test literal preserves the URI redirect's per-path derivation instead
    # of collapsing every test in the file onto one server graph.
    "test_17659_consolidation_recovery.py": {"worker17659": "redirect-derived per-path"},
    # 2026-08-28 merge-reconciliation: #1785/#1816 files use the 'registry'
    # literal (session/extraction tests) — routed so the markers gate passes
    # repo-wide.
    "test_capture_session.py": {"registry": "session-capture"},
    # #3665: `_provision` seeds the org's REAL `created_at` into the registry
    # graph (the column the cohort is derived from) and the cap's cohort
    # resolution reads that same graph, so the literal IS the seed→resolution
    # coupling — a test_* rename would seed a different graph than the code
    # resolves. Same class as test_quota/test_commit_endpoint.
    "test_cohort_cost_cap.py": {"registry": "prod-coupled"},
    "test_cross_tenant_read_isolation.py": {"registry": "prod-coupled"},  # #3663 — registry control-plane seeding for the cross-tenant read proof
    "test_graph_storage.py": {"registry": "prod-coupled"},  # #5331 — the byte-meter fixture seeds an org through the registry namespace (the literal is the namespace PROD resolves; same class as test_cross_tenant_read_isolation)
    # The `reg` fixture (the two T7 registry-lane cases; the rest of the file
    # is Supabase-lane) reads the graph handle `_reg_seed_org` / `_reg_seed_key`
    # seed through `TortoiseSDK(namespace="registry")._get_registry()`, and the
    # rotate-key path under test resolves that same canonical namespace
    # (`_make_sdk(namespace="registry")`). A `test_*` rename would seed a
    # different graph than the code under test reads. Same `prod-coupled` class
    # as test_cohort_cost_cap / test_onboarding_state_cas.
    "test_rotate_key.py": {"registry": "prod-coupled"},
    # #2728: `_seed_org` / `_seed_member` seed the Team + Graph/Membership
    # control-plane nodes through the CANONICAL `registry` namespace the new
    # per-graph pack routes resolve (`_resolve_graph_data_namespace` reads the
    # registry graph's `graph_list`), so the literal IS the namespace PROD code
    # resolves — same `prod-coupled` class as test_github_connect. A `test_*`
    # rename would seed a DIFFERENT graph than the routes under test read.
    "test_pack_selection_by_graph.py": {"registry": "prod-coupled"},
    "test_3926_error_prop_guard.py": {"registry": "prod-coupled"},  # #3926 — the literal IS the canonical namespace PROD code resolves
    "test_index_docs_api.py": {"registry": "index-docs"},
    # #3553: the CAS concurrency tests provision + tear down REAL Team nodes in
    # the registry control-plane graph (the same graph `_get_registry()` and the
    # production onboarding-state reader/writer resolve), so the literal IS the
    # canonical namespace the code under test uses.
    "test_onboarding_state_cas.py": {"registry": "prod-coupled"},
    "test_session_extraction_modes.py": {"registry": "session-extraction"},
    # #3520: `_provision_team` seeds the registry Team node the onboarding-state
    # writer MATCH…SETs — receipts and `last_error` live on that node, so the
    # literal IS the canonical namespace PROD resolves. Same `prod-coupled` class
    # as test_github_connect / test_onboarding_state_cas, and the same
    # `_make_sdk(namespace="registry")._get_registry().query(CREATE :Team …)`
    # construction. (Reviewer read: without this entry the new test file reds
    # test_markers→test-slow (b)→python-ci-gate, blocking the change.)
    "test_session_capture_status.py": {"registry": "prod-coupled"},
    # #3516: `_seed_team_graphs(sdk, org, ...)` seeds the Team through
    # `_make_sdk(namespace="registry")._get_registry()`, i.e. the CANONICAL
    # namespace PROD code resolves for the registry control plane — the same
    # construction and the same seed→resolution coupling as
    # test_session_capture_status / test_github_connect / test_agent_signup.
    # A `test_*` rename would seed a DIFFERENT graph than the endpoint under
    # test reads. Same `prod-coupled` class as its neighbours above.
    "test_3516_client_captured_at.py": {"registry": "prod-coupled"},
    "test_agent_signup.py": {"registry": "prod-coupled"},
    # #10046: the two `namespace="registry"` matches in this module are TEXT fed
    # to `ast.parse`, never a construction — `test_a_literal_namespace_is_not_an
    # _org_scoped_site` hands the record-tenant scanner a synthetic source
    # snippet, and the other is the same literal quoted in that test's own
    # docstring. ⛔ **NO ROW, and that is deliberate (#11929; #13584 review).**
    # This
    # guard used to grep file TEXT, so it could not tell a string sample from a
    # real construction and both matches red `test-slow (e)` without a row. The
    # span scanner now classifies STRING and COMMENT tokens first
    # (`_string_and_comment_spans`), so both matches are skipped as samples
    # and the declaration below went dead. **A dead routing row is not harmless:
    # it would silently ROUTE a real `namespace="registry"` construction added
    # to this file later** — the fail-OPEN direction. MEASURED at this head:
    # `_namespace_literals_in_source(test_10047_record_every_lane.py)` yields
    # `[]`, so re-adding the row buys nothing and costs that silence.
    #
    # (The two matches are still `"registry"` ON PURPOSE — that is the spelling
    # PROD resolves and the exact shape the doubled-predicate P1 mis-counted.
    # Renaming either to a `test_*` namespace would make the pin exercise a
    # spelling no prod lane uses.)
    #
    # #7677: the retry-idempotency tests drive REAL org creation through the
    # registry control plane — `_make_sdk(namespace="registry")._get_registry()`
    # is the same construction the endpoint under test uses, and the behaviour
    # being pinned (a same-owner retry resolving to the org the abandoned first
    # attempt already committed, via ``owned_org_replay_by_name``) is the seed→resolution
    # coupling itself. A test_* rename would exercise a DIFFERENT graph than the
    # code resolves, which is the one thing these tests must not do. Same
    # prod-coupled class as test_agent_signup / test_cohort_cost_cap.
    "test_7677_create_org_retry_idempotent.py": {"registry": "prod-coupled"},
    "test_agent_signup_idempotency.py": {"registry": "prod-coupled"},
    "test_billing.py": {"registry": "prod-coupled"},
    "test_cli_serve.py": {"registry": "prod-coupled"},
    "test_commit_endpoint.py": {"registry": "prod-coupled"},
    "test_dr_endpoints.py": {"registry": "prod-coupled"},
    "test_export_delete.py": {"registry": "prod-coupled"},
    "test_free_team_entitlement.py": {"registry": "entitlement-gate"},   # added with ci-surfaces drift fix (#1929) — file now runs in selection
    "test_one_free_org_entitlement.py": {"registry": "entitlement-gate"},  # #2789/#2822: same registry-resolve seeding via _make_sdk(namespace="registry") — declared with the manifest drift fix
    "test_github_index_lifecycle.py": {"registry": "prod-coupled"},
    "test_hosted_auth.py": {"registry": "prod-coupled"},   # C2 #2111 TestTkPrefixAuth mirrors test_hosted_api's registry-resolve pattern
    # #14135: the authenticated MCP fixture mints its disposable org + API key
    # through `ha._make_sdk(namespace="registry")`, mirroring `test_hosted_api`'s
    # `client` fixture — the literal IS the namespace the hosted auth resolver
    # reads, so a `test_*` rename would seed a registry graph the resolver never
    # opens and every request would 401 over an empty control plane. `db_path` is
    # `tmp_path`-bound via `_pin_db_path`, so the shared-graph hazard is closed by
    # the redirect's per-path derivation, not by a rename.
    "test_10893_pre_handler_parts.py": {"registry": "prod-coupled"},
    "test_hosted_api.py": {"registry": "prod-coupled",
                           "team-002": "team-identity"},
    "test_acl_graph_users.py": {"registry": "prod-coupled"},   # C4 #2113 — team seeding via _make_sdk(namespace="registry")
    "test_delivery_tenancy.py": {"registry": "prod-coupled"},  # C6 #2115 — registry seeding in _spine_env
    "test_tenancy_spine.py": {"registry": "prod-coupled"},   # C5 #2114 — registry seeding in _spine_env
    # #8906: the new door-level suite mirrors `test_tenancy_spine`'s seeding — the
    # literal IS the namespace prod's control plane resolves
    # (`hosted_api._make_sdk(namespace="registry")`), so a `test_*` rename would
    # seed a graph the auth resolver never reads and every arm would pass over an
    # empty registry. `db_path` is `tmp_path`-bound, so the shared-graph hazard is
    # closed by the redirect's per-path derivation, not by a rename.
    "test_8906_points_gate_counts_write_graph.py": {"registry": "prod-coupled"},
    "test_hosted_volunteer_context.py": {"registry": "prod-coupled"},   # #2103 (W4C) — registry control-plane mint/revoke mirrors test_hosted_auth
    "test_capture_phase_d_dedup.py": {"team-001": "team-identity"},  # #2104 (W5-D) — hosted _make_sdk(namespace="team-001") mirror arm
    # #11702's `_EP_FLAG_CONV` hosted arm is the SAME construction as
    # test_capture_phase_d_dedup's mirror arm — it reaches the graph the REAL
    # `POST /v1/sessions` route just wrote, using the shared `team-001` org that
    # `tests/test_hosted_api.py`'s `client` fixture authenticates as — but it
    # declares NO literal: it spells the id as the fixture's own `TEST_ORG_ID`
    # (#11905), so the scan has nothing literal to see and the routing fact
    # stays single-source in the fixture. The empty dict is the "considered,
    # nothing to route" declaration (#4290's form), which keeps this module's
    # key greppable and pinned by test_namespace_routing_table_keys_exist
    # without whitelisting anything.
    # ⛔ Do NOT add a `{"team-001": …}` entry here. That form (what #11900's
    # d206b12b added, and #11905 rejected — it re-states a routing fact the
    # fixture already owns) re-authorises EVERY future `namespace="team-001"`
    # in this module instead of reddening the guard; measured, the literal goes
    # from 1 failed back to 1 passed. Same hole, still live elsewhere in this
    # table: THREE declared rows outlive their literal — `test_onboarding_state.py`
    # and its `…_split_checkpoint` / `…_split_projection` siblings, all
    # `registry` — tracked as #11929. Cite it; do not widen it. (Count them per
    # file across BOTH scanned roots: `test_billing_upgrade.py`'s `registry`
    # literal lives under `tests/e2e/`, so that row is LIVE.)
    "test_11702_absent_belief_state.py": {},
    "test_capture_loop_responsiveness.py": {"registry": "prod-coupled"},  # #3086 — the capture-writer loop-affinity proof reaches the graph class via _make_sdk(namespace="registry") to record writer-thread affinity
    # #3718: the concurrent-commit cases read the MeteringRecord back through
    # the CANONICAL registry namespace — the graph prod's `_record_write_op`
    # writes — because the assertion IS the write-op count production billed
    # (one per logical payload; the double-apply defect bills two). Same
    # `prod-coupled` class as test_commit_endpoint / test_dr_endpoints /
    # test_capture_loop_responsiveness: the read is PINNED to the production
    # namespace because it must observe the op the production writer billed; if
    # the two are ever decoupled the read returns 0 rows and the leading
    # `assert rows and …` fails LOUDLY (it never passes vacuously).
    "test_dataplane_lane_loop_responsiveness.py": {"registry": "prod-coupled"},
    "test_import_endpoint.py": {"registry": "import-ledger"},
    "test_issue_4010_sessions_unlimited.py": {"registry": "prod-coupled"},  # #4010: registry seeding (org_create + registry-lane auth) mirrors test_quota/test_commit_endpoint
    "test_index_mcp.py": {"registry": "prod-coupled",
                           "e2e-900": "redirect-derived per-path"},
    "test_invites_email_http.py": {"registry": "prod-coupled"},
    "test_invites_http.py": {"registry": "prod-coupled"},
    "test_invite_fusion_http.py": {"registry": "prod-coupled"},    # #2003 (W7): registry lane invite-fusion HTTP tests
    "test_invite_fusion_docker.py": {"registry": "prod-coupled"}, # #2003 (W7): docker-lane fusion journeys
    "test_mcp_http.py": {"registry": "prod-coupled"},
    # #13886: the capstone V2 suite provisions the `:Team` node its tenant-HTTP
    # fixture authenticates as, and the quota gate resolves that team's limits
    # through the REGISTRY namespace (`quota.resolve_org_limits` calls
    # `_make_sdk(namespace="registry")`, never the caller's handle) — so the
    # literal IS the namespace PROD code reads. MEASURED: renaming it to
    # `test_registry` (this guard's own suggested remedy, and the first attempt)
    # left every WRITE case refused `team limits missing max_points for resource
    # 'points'` and 21 of the file's cases red, because the team was seeded in a
    # graph the resolver never reads. The `prod-coupled` class exactly, like
    # test_mcp_http / test_12943 above; the db_path is tmp_path-bound so the
    # shared-graph hazard is closed by the redirect's per-path derivation, not by
    # a rename.
    "test_13036_capstone_v2.py": {"registry": "prod-coupled"},
    "test_mcp_server_auth_modes.py": {"registry": "prod-coupled"},   # C2 #2111 TestTenantModeDefault tk_ resolve mirrors test_mcp_http's registry pattern (the #2657 TestAskConnectedAssemblyExposure selfhost site went with the ask surface, #3849)
    "test_metering.py": {"registry": "prod-coupled"},
    # #3825: the metering-WINDOW tests put a real billing anchor on an org's
    # ``:Team`` node and drive the ledger through the production writer; the
    # registry store IS the coupling under test (same class as test_metering).
    "test_metering_period_window.py": {"registry": "prod-coupled"},
    # #4488: same class as test_metering — the fixture pins TORTOISE_DB_PATH so
    # the embedding writer resolves the SAME store the fixture seeded, and the
    # canonical registry namespace IS that coupling. A test_* rename would seed
    # a different graph than the writer resolves.
    "test_embed_metering.py": {"registry": "prod-coupled"},
    # #4489: same class as test_metering — the fixture pins TORTOISE_DB_PATH so
    # the registry-lane writer and reader address the dbs the SDK uses.
    "test_retrieval_metering.py": {"registry": "prod-coupled"},
    "test_namespace_uri_mode.py": {"registry": "assertion",
                                   "team-abc123": "assertion"},
    "test_onboarding_endpoints.py": {"registry": "prod-coupled"},
    "test_onboarding_integration.py": {"registry": "prod-coupled"},
    # #2007 W12: the selfhost lane's SDK namespace IS the literal "selfhost"
    # (`selfhost.py:532`, `selfhost_api.py:222/233/236` construct
    # `TortoiseSDK(namespace="selfhost")`), and the test drives that same
    # lane end to end — a `test_*` rename would exercise a namespace prod
    # never resolves.
    "test_onboarding_selfhost_w12.py": {"selfhost": "prod-coupled"},
    # #8544: same `selfhost` literal class as test_onboarding_selfhost_w12
    # above. The driver's guard constructs `TortoiseSDK(db_path=…,
    # namespace="selfhost")` to dump the graph the self-host daemon actually
    # opens, and `selfhost_graph_name()` must equal `org_<SELFHOST_ORG_ID>` —
    # a `test_*` rename would archive a graph prod never resolves. The named
    # equality assertion fails LOUDLY on a decoupling rather than passing.
    "test_selfhost_backup.py": {"selfhost": "prod-coupled"},
    # #3517 parity: `_provision_org` seeds the registry Team node directly
    # (`_ha._make_sdk(namespace="registry")._get_registry()`) because the
    # onboarding state the surfaces under test write lives ON that node — a
    # `MATCH ... SET`, so the seed and the resolution must be the SAME graph.
    # A test_* rename would seed a different graph than `hosted_api` resolves.
    "test_onboarding_session_recording_parity.py": {"registry": "prod-coupled"},
    # #3912 repair guard: TestGuardHelpers.test_registry_cross_check_keys_on_
    # namespace_not_display_name seeds a `Graph` row into the registry graph and
    # then calls `_has_scoped_graphs`, whose OWN body constructs
    # `TortoiseSDK(namespace="registry")` (sdk.py L1784 maps that literal to
    # `registry_tortoise`). Seed and read must therefore be the SAME graph: a
    # test_* rename would seed a verbatim test_* graph while the guard still
    # read `registry_tortoise`: the first arm then passes VACUOUSLY (the seeded
    # row is invisible, so nothing is "scoped") and the second goes red
    # (`assert False is True`) — the custom-graph row is never found. Renaming
    # breaks the coupling; the namespace IS the identity here. VERIFIED by
    # rename probe this task.
    "test_onboarding_false_completion_repair.py": {"registry": "prod-coupled"},  # #3912: registry seed read back by the guard's own TortoiseSDK(namespace="registry")
    "test_onboarding_truth_surface.py": {"registry": "prod-coupled"},  # #3670/#3671/#3681: registry-resolve seeding for the server-owned capture receipts (same _make_sdk(namespace="registry") lane as the siblings above)
    "test_onboarding_seed_endpoint.py": {"registry": "prod-coupled"},  # #1999 (W3): seed/decide endpoint tests
    "test_onboarding_state_split_checkpoint.py": {"registry": "prod-coupled"},
    "test_onboarding_state_split_init.py": {"registry": "prod-coupled"},
    "test_onboarding_state_split_patch.py": {"registry": "prod-coupled"},
    "test_onboarding_state_split_projection.py": {"registry": "prod-coupled"},
    "test_onboarding_state.py": {"registry": "unit-only"},
    "test_pack_state.py": {
        "tenant-a": "team-identity", "tenant-b": "team-identity",
        "team-k": "team-identity", "t-reg-2": "team-identity",
        # ⛔ `mcp-team` was declared here and REMOVED (#11929; #13584 review): it
        # occurs zero times in this file, so the row could never be consulted —
        # and a dead routing row does not merely do nothing, it would ROUTE a
        # real `namespace="mcp-team"` added later instead of reddening. MEASURED
        # at the review head: `grep -c mcp-team tests/test_pack_state.py` → 0.
        # (A FURTHER dead row, distinct from the three #11929 rows — do not
        # re-count and widen that issue's count.)
        "t-bf-1": "team-identity",
    },
    "test_quota.py": {"registry": "prod-coupled"},
    # #9567 capstone: D11/D12 drive the SHIPPED quota gate, whose resolver
    # (`tortoise.quota.resolve_org_limits`) builds its own
    # `_make_sdk(namespace="registry")`. So the literal IS the namespace PROD
    # code resolves — the seed and the resolution must read one graph, exactly
    # the `prod-coupled` class as test_quota.py beside it.
    "test_9567_record_capstone.py": {"registry": "prod-coupled"},
    "test_sdk_legacy_coverage.py": {"team-beta": "assertion"},
    "test_writer_inventory.py": {"registry": "prod-coupled"},
    "test_ask_sdk.py": {
        "team-a": "assertion", "team-b": "assertion",
    },
    "test_session_key_http.py": {"registry": "prod-coupled"},
    "test_session_key_recovery_gate.py": {"registry": "prod-coupled"},  # #2380 — recovery-gate registry-lane parity via TortoiseSDK(namespace="registry")
    "test_own_key_selfservice_2446.py": {"registry": "prod-coupled"},  # #2446 — the own-key slice's registry/selfhost lane parity seeds Team/Membership/APIKey through TortoiseSDK(namespace="registry"), the canonical namespace prod resolves (same class as the #2380 sibling above); renaming it would break the seed→resolution coupling
    "test_signup_token_revoke.py": {"registry": "prod-coupled"},
    "test_suspension_parity.py": {
        "registry": "prod-coupled", "reg-team-1": "team-identity",
    },
    "test_billing_upgrade.py": {"registry": "prod-coupled"},
    # #2724 churn-wave hygiene (2026-09-09): the attribution/oauth registry +
    # team-identity surfaces — the namespace literal IS the identity under
    # test, so renaming it would decouple the seed from the resolution the
    # test asserts. (Files: #2600 attribution (#2599 Phase 2 for the
    # machine-model file), #524 OAuth for the mcp file.)
    "test_attribution_actor.py": {"registry": "prod-coupled",   # :171/:192/:454/:500 — db_path-pinned registry lane (TortoiseSDK at :171/:192, _make_sdk at :454/:500) mirrors hosted_api
                                  "team-strip-2600": "team-identity",   # :468 — the registry seed, the contextvar and the read-back all key off this team id
                                  "team-sweep-2600": "team-identity"},  # :530/:550 — the sweep fixture's own seeded team id is its graph
    "test_attribution_machine_model.py": {"registry": "prod-coupled"},   # :178 — _make_sdk(namespace="registry") mirrors the hosted_api registry resolve
    # #3718 (read half): :114 — _make_sdk(namespace="registry") WARMS the same
    # registry graph the hosted read handlers resolve (the anchor must be warm
    # for the embedded lane to survive between requests). A test_* rename would
    # warm a different graph and leave the prod registry anchor cold — same
    # class as test_attribution_machine_model / test_metering.
    "test_read_routes_loop_responsiveness.py": {"registry": "prod-coupled"},
    "test_oauth_mcp.py": {"team-free-001": "team-identity"},   # :1342 — the OAuth token's org_id IS the graph namespace the journal assert reads
    # e2e-900 (cycle-4 P2-7 / cycle-5 P1-5): the SHARED non-test team_e2e-900
    # graph of the index suite — routed by REDIRECT DERIVATION, not rename:
    # the SDK maps the literal to team_e2e-900, the redirect derives
    # test_<stem>_<hash12(session+path)> per construction — each test's fresh
    # db path yields a per-test isolated graph and same-path SDKs share (the
    # embedded analog). A per-file test_* constant was tried and REVERTED
    # (documented divergence): the redirect honors test_* verbatim, collapsing
    # every test in a file onto ONE server graph (77 URI failures).
    "test_index_surfacing.py": {"e2e-900": "redirect-derived per-path"},
    "test_index_restore.py": {"e2e-900": "redirect-derived per-path"},
    "test_index_directory.py": {"e2e-900": "redirect-derived per-path"},
    # #5137 landed this fixture without a route, which reds this guard on main.
    # The gold fixture writes :Source rows into an EMBEDDED graph reached through
    # the `shared_embedded_db` path (the redirect derives a per-path test_* graph);
    # "gold" is a fixture graph name, not a server graph the SDK resolves from the
    # registry and not a production-shape namespace.
    "test_document_source_gold.py": {"gold": "test-constructed"},
    # #9328 landed this two-tenant lane without a route, which reds this guard on
    # main. The literal is PROD-COUPLED, not incidental: the fixture seeds the
    # orgs / graphs / `tk_` keys through the CANONICAL registry namespace, and
    # the app it then drives resolves (and writes under) that same namespace via
    # `_make_sdk(namespace="registry")` + the `TORTOISE_DB_PATH` pin. Renaming
    # it makes the seed land on `test_9192_registry_tortoise` while the auth path
    # reads `registry_tortoise` — MEASURED here: the rename reds
    # `test_a_registry_graph_id_is_never_installed` and
    # `test_an_org_wide_credential_is_refused_not_guessed` (2 failed, 23 passed);
    # with the literal restored the file is 25 passed. Same class (and same
    # failure shape) as the `test_quota`/`test_github_connect` entries above.
    "test_9192_tenant_armed_by_request.py": {"registry": "prod-coupled"},
    # #9567: the allowance resolver reads the org row from the CANONICAL
    # control-plane namespace PROD code resolves (`hosted_api._make_sdk(
    # namespace="registry")`, hosted_api.py:1783), and these three fixtures
    # seed the `:Team` row the resolver then reads back. The literal IS the
    # namespace the code under test resolves — same `prod-coupled` class as
    # test_quota / test_metering_period_window / test_github_connect beside it.
    # A `test_*` rename would seed `test_..._registry_tortoise` while the
    # resolver reads `registry_tortoise`: the seed would land on a graph
    # nothing reads, so the fixture would pass over an EMPTY row and the
    # allowance lookup would silently take its "no record" branch instead of
    # the seeded one. Renaming here is the vacuous-pass shape, not a fix.
    "test_agent_ops_pack.py": {"registry": "prod-coupled"},
    "test_domain_validators.py": {"registry": "prod-coupled"},
    "test_vocab_gating_callers_5163.py": {"registry": "prod-coupled"},
    # pre-existing main-red literals (tracked by #16706/#9443/#13479): each is
    # either the canonical registry namespace prod resolves (prod-coupled) or a
    # tmp_path-bound embedded namespace whose shared-graph hazard is closed by
    # the per-path redirect (redirect-derived per-path).
    "test_11713_phase2_kind_check.py": {"registry": "prod-coupled"},
    "test_17319_github_repo_graph_routing.py": {"registry": "prod-coupled"},
    "test_17488_hold_vetoed_reversible_unmerge.py": {"team-17488": "redirect-derived per-path"},
    "test_17582_permission_w2_enforcement.py": {"org-17582": "redirect-derived per-path"},
    "test_reconciliation_inbox.py": {"inbox": "redirect-derived per-path"},
    "test_17125_dependson_coherence_and_readers.py": {
        "ns-17125": "redirect-derived per-path",
        "team-17125": "redirect-derived per-path",
        "ns-17125-f1": "redirect-derived per-path",
        "ns-17125-r2f1": "redirect-derived per-path",
        "ns-17125-r3p2": "redirect-derived per-path",
        "ns-17125-r4p22": "redirect-derived per-path",
        "ns-17125-r4p23": "redirect-derived per-path",
        "ns-17125-r4p23-full": "redirect-derived per-path",
        "ns-17125-r5p21": "redirect-derived per-path",
        "ns-17125-r5p22": "redirect-derived per-path",
        "ns-17125-r6p21": "redirect-derived per-path",
        "ns-17125-r6p22": "redirect-derived per-path",
        "ns-17125-r6p245": "redirect-derived per-path",
        "ns-17125-r7p21": "redirect-derived per-path",
        "ns-17125-r7p22": "redirect-derived per-path",
        "ns-17125-r7p23": "redirect-derived per-path",
        "ns-17125-r8p21": "redirect-derived per-path",
        "ns-17125-r9p21": "redirect-derived per-path",
        "ns-17125-r9p22": "redirect-derived per-path",
        "ns-17125-r9p22-fwd": "redirect-derived per-path",
    },
    # #17903: the Stripe webhook conversion fixture builds the same embedded
    # `registry` namespace hosted_api._make_sdk(namespace="registry") reads in
    # the registry lane (tmp_path-bound, per-test isolation).
    "test_17903_conversion_tracking.py": {"registry": "prod-coupled"},
}

# ── ROUTED_SELECT_GRAPH_SITES (cycle-6 P2-10) ───────────────────────────────
# dict[file, dict[literal-or-descriptor, disposition]]:
#   "read-only"              — the site only reads (count/assert).
#   "unit-mock"              — MagicMock/param — no live graph.
#   "endpoint-constrained"   — the WRITE target's name is production-shape by
#                              CONTRACT (the DR drill endpoint resolves
#                              org_{org_id} from the registry; the backup
#                              endpoint dumps teams.graph_name). Renaming
#                              breaks the endpoint contract (VERIFIED this
#                              task) — declared, never silent.
#   "test-constructed"       — the test builds its OWN dedicated server graph
#                              and hands its name straight to the code under
#                              test; NOT production-shape, and no endpoint or
#                              registry resolves it — so no contract fixes the
#                              name, but it must stay CONSISTENT between the
#                              seed, the call and the read-back assert.
ROUTED_SELECT_GRAPH_SITES: dict[str, dict[str, str]] = {
    # #5711/#5062: the nine backup-ledger sites take the registry handle
    # straight from their own FalkorProjection and hand it to `create_backup`
    # / `_backup_graph` DIRECTLY — the file never imports `tortoise.hosted_api`
    # and makes no endpoint call, so NOTHING resolves `registry_tortoise`:
    # `create_backup` consumes the passed handle verbatim
    # (`hosted_backup.py:1520-1530`; `_stamp_backup_latest` at :1490-1494).
    # Verified, not assumed: replacing all nine literals with a scratch name
    # leaves the module green, so the name is NOT production-shape by
    # contract. Production's backup handle is `registry_control_plane`, a
    # different name (`hosted_api.py:26682-26704`, `sdk.py:3161`). Declared
    # `test-constructed`, matching this table's in-file precedent for the
    # identical direct-create_backup stamp-seam scratch handle `"registry_3895"`
    # (:283) and its own criterion at :228-232 ("nothing resolves X...").
    "test_backup_ledger_5062.py": {
        '"registry_tortoise"': "test-constructed",
    },
    "test_dr_endpoints.py": {
        'f"org_{org_id}"': "endpoint-constrained",  # seed write — drill/backup resolve org_{id}
        # #2823 Supabase-lane sweep seed — the DATA plane stays FalkorDB in
        # both lanes; the endpoint resolves graph_name from organizations.graph_name
        'f"org_{tid}"': "endpoint-constrained",  # Supabase-lane sweep seed write
        '"org_team_x"': "endpoint-constrained",  # post-drill count assert + #4233 marker write (drill/backup resolve org_{id})
        # #2313 custom-graph drill seeds (per-graph sweep/restore E2E); the
        # server-lane _clean_team_graphs fixture drops team_* graphs per test
        '"team_team_x_g_c1"': "endpoint-constrained",  # custom drill seed write
        '"team_team_x_g_x"': "endpoint-constrained",   # custom drill seed write
        # #2304 tombstoned-oldest sweep E2E — custom-graph seed named
        # team_team_x_g_dead (namespace registry row kind:'custom')
        '"team_team_x_g_dead"': "endpoint-constrained",  # custom drill seed write
        # #3813 read-bound guards — these call `_restore_into_temp_verify_swap`
        # DIRECTLY (never the drill endpoint): the test seeds a raw source and
        # a raw stale target, hands the target's name to the helper as
        # `live_name`, and reads it back. Test-constructed, not
        # production-shape — nothing resolves org_swap_*/org_bound_* from a
        # registry, so `endpoint-constrained` would be false here.
        '"org_swap_source"': "test-constructed",   # seeded source for the swap
        '"org_swap_target"': "test-constructed",   # live target + read-back
        '"org_bound_source"': "test-constructed",  # seeded source (ordinary-bound guard)
        '"org_bound_target"': "test-constructed",  # live target (ordinary-bound guard)
        # #4233 outcome-settle guards — same direct-helper shape as the #3813
        # block above: a raw source and a raw destination whose names are
        # handed straight to `_restore_into_temp_verify_swap` /
        # `_graph_copy_with_restore_bound` / `_restore_copy_settled` and read
        # back. Test-constructed, not production-shape.
        '"org_settle_source"': "test-constructed",  # seeded source
        '"org_settle_target"': "test-constructed",  # destination + read-back
    },
    "test_eval_ingest_cache.py": {
        'f"org_{namespace}"': "endpoint-constrained",  # #2626 regression — own-graph cleanup delete (namespace=icache-<tag>-<uuid>, docker lane)
    },
    "test_writer_inventory.py": {
        '"team_myapp"': "endpoint-constrained",  # seed write — backup dumps teams.graph_name
        # #1903 graph_name-parity sites: raw select_graph(f"org_{org_id}")
        # seed + restore probes on the test team's own graph (#2025 merge
        # freshness — main added the literals without routing; gate reds
        # otherwise, #1970 main hygiene).
        'f"org_{org_id}"': "endpoint-constrained",
    },
    "test_onboarding_state_split_checkpoint.py": {
        # #2001 W5: no select_graph("org_*") site in this split (registry lane
        # only) — a deliberate "considered, nothing to route" entry.
    },
    "test_onboarding_state_split_init.py": {
        'f"org_{org_id}"': "endpoint-constrained",  # #2001 W5 node read/delete probes
    },
    "test_onboarding_state_split_patch.py": {
        'f"org_{org_id}"': "endpoint-constrained",  # #2001 W5 node read/delete probes
    },
    "test_onboarding_state_split_projection.py": {
        # #2001 W5: no select_graph("org_*") site in this split (endpoint/registry
        # reads only) — a deliberate "considered, nothing to route" entry.
    },
    "test_pack_state.py": {
        "legacy_graph": "read-only",  # variable — legacy-graph PackInstall assert
    },
    # #3845 fork-slot wedge: the harness builds its OWN dedicated graphs — one
    # per round (wedge / nofork / retry) — because the defect being reproduced
    # is a GRAPH.COPY module fork, so the round must own the live destination
    # the fork child was told to copy. The names are test-constructed, not
    # production-shape: nothing outside the harness resolves them, and they
    # must stay byte-for-byte because the reap is keyed to THIS daemon's socket
    # prefix and each round's assertions read back the same graph it seeded.
    # Renaming would not break a prod contract, it would silently turn a
    # wedge round into a no-op against an empty graph.
    "test_fork_slot_wedge_3845.py": {
        '"org_wedge"': "test-constructed",    # round 1 — the graph the fork copies
        '"org_nofork"': "test-constructed",   # rounds 2-3 — control + post-copy read
        '"org_retry"': "test-constructed",    # round 4 — retry-after-reap target
    },
    "test_navigation.py": {
        "name (MagicMock param)": "unit-mock",
    },
    "test_dump_edge_asymmetry_3895.py": {
        # #3895: a scratch registry handle for the create_backup stamp seam
        # (`_stamp_backup_latest` MATCHes Team.id) — the test seeds it itself
        # and no production seam resolves the name.
        '"registry_3895"': "test-constructed",  # scratch registry handle for create_backup's stamp seam
    },
    # #4290: declared per the new-test-file registration rule. ZERO sites by
    # construction — the finding-provenance gate is hermetic over a temp git
    # repo and never calls select_graph; the key is a deliberate "considered,
    # nothing to route" statement, and test_select_graph_routing_table_keys_exist
    # pins that the module really exists.
    "test_finding_provenance.py": {},
}

# Carve-out / non-migrated files exempt from both guards.
_GUARD_EXEMPT_FILES = {
    "test_embedded_lifecycle.py",          # documented carve-out (Task 9 set)
    "test_embedded_lifecycle_fast_close.py",
    "test_flip_gate.py",                    # carve-out (RAW_EMBEDDED_ALLOWLIST)
    "test_hosted_backup.py",               # carve-out — untouched
    "_embedded.py",                        # seam helper
    "test_redirect_seam.py",               # epic seam unit surface
    "test_wipe_server.py",
    "test_round_trip_parity.py",
    "test_loopback_predicate_single_source.py",
    "test_uri_env_mutations_declared.py",  # this task's own guard file
    "test_markers.py",
    "test_derived_names.py",
}


def _string_and_comment_spans(src: str) -> list[tuple[int, int]]:
    """Absolute character spans of STRING and COMMENT tokens (#13584 review).

    A call spelling that lives INSIDE a string is TEXT, not a construction:
    `test_12943_cache_leg.py` asserts `"_make_sdk(" in inspect.getsource(...)`,
    and counting that spelling as a call site made this guard report a phantom
    site at the ASSERT's line — its paren-balance walk then swept up the
    `namespace="orgA"` literal of a construction hundreds of lines below,
    which the scan finds on its own. The guard's evidence named a line that
    holds no construction, which is the wrong thing to hand a triager.

    Skipping these spans cannot hide a real construction: a CALL is code, so
    it is never inside a STRING token. An f-string's expression part is still
    scanned — PEP 701 tokenises it as its own code tokens, and its literal
    parts are FSTRING_MIDDLE, which this does not skip either.

    Best-effort on a file that cannot tokenise: whatever spans were found are
    returned, so the failure direction is "scan more", never "skip the file".
    """
    starts = [0]
    for line in src.split("\n"):
        starts.append(starts[-1] + len(line) + 1)
    spans: list[tuple[int, int]] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type in (tokenize.STRING, tokenize.COMMENT):
                spans.append((starts[tok.start[0] - 1] + tok.start[1],
                              starts[tok.end[0] - 1] + tok.end[1]))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return spans


def _namespace_literals_in_source(src: str):
    """Yield (1-based line, literal) for every namespace="..." literal in a
    TortoiseSDK(/_make_sdk(/sdk_factory( call block. Factored out of the file
    walk so the string-blindness above is pinnable on a synthetic source."""
    spans = _string_and_comment_spans(src)

    def _inside_string_or_comment(pos: int) -> bool:
        return any(a <= pos < b for a, b in spans)

    for m in _CALL_RE.finditer(src):
        if _inside_string_or_comment(m.start()):
            continue
        start = m.end()
        depth = 1
        i = start
        while i < len(src) and depth:
            if src[i] == "(":
                depth += 1
            elif src[i] == ")":
                depth -= 1
            i += 1
        block = src[m.start():i]
        nm = _LITERAL_RE.search(block)
        if not nm:
            continue
        line = src.count("\n", 0, m.start()) + 1
        yield line, nm.group(2)


_CALL_RE = re.compile(r"\b(TortoiseSDK|_make_sdk|sdk_factory)\s*\(")
_LITERAL_RE = re.compile(r"namespace\s*=\s*(['\"])([^'\"]+)\1")


def _sdk_call_namespace_literals():
    """Yield (file_name, line_number, literal) for every namespace="..."
    literal inside TortoiseSDK(/_make_sdk(/sdk_factory( call blocks of
    scanned (migrated) test files. Single-quoted literals are matched too
    (review P2: a namespace='team-x' must not evade); comment lines are
    skipped; f-strings/variables (runtime values) are out of scope — the
    redirect's per-path derivation covers them."""
    from tests._embedded import TEST_NO_REDIRECT_STEMS
    exempt = _GUARD_EXEMPT_FILES | set(TEST_NO_REDIRECT_STEMS)
    for f in sorted(_TESTS_ROOT.glob("test_*.py")) \
            + sorted((_TESTS_ROOT / "e2e").glob("test_*.py")):
        if f.name in exempt:
            continue
        src = f.read_text(encoding="utf-8")
        for line, literal in _namespace_literals_in_source(src):
            yield f.name, line, literal


def _select_graph_literals():
    """Yield (file_name, line_number, arg) for every select_graph(...) call
    whose first argument is a team_/registry_-prefixed literal or f-string in
    a scanned (migrated) test file (review P2: f-strings like
    f"org_{org_id}" must be caught — the historical write site
    test_dr_endpoints L106 is exactly that shape; an un-routed new one reds)."""
    from tests._embedded import TEST_NO_REDIRECT_STEMS
    exempt = _GUARD_EXEMPT_FILES | set(TEST_NO_REDIRECT_STEMS)
    sg_re = re.compile(r"\.select_graph\s*\(\s*(f?)(['\"])")
    for f in sorted(_TESTS_ROOT.glob("test_*.py")) \
            + sorted((_TESTS_ROOT / "e2e").glob("test_*.py")):
        if f.name in exempt:
            continue
        src = f.read_text(encoding="utf-8")
        for m in sg_re.finditer(src):
            is_f = m.group(1) == "f"
            quote = m.group(2)
            body = src[m.end():]
            end = body.find(quote)
            if end < 0 or end > 80:
                continue  # malformed/opaque — not a static literal
            literal = body[:end]
            if literal.startswith(("org_", "registry_")):
                line = src.count("\n", 0, m.start()) + 1
                rendered = f"{quote}{literal}{quote}"
                if is_f:
                    rendered = f"f{rendered}"
                yield f.name, line, rendered


def test_a_call_spelling_inside_a_string_is_not_a_construction():
    """#13584 review: the guard's own evidence must name a LINE that holds a call.

    `test_12943_cache_leg.py` asserts `"_make_sdk(" in inspect.getsource(...)`.
    Counting that TEXT as a call site made the guard report a phantom site at
    the assert's line, and its paren walk then swept up the `namespace="orgA"`
    of a construction further down — so the guard red-ed naming a line with no
    construction in it, and the triage that followed had to declare a literal
    for a site that does not exist there.

    DISCRIMINATING: with the string-blind scanner this source yields TWO
    entries (the phantom at line 3 plus the real one at line 4); with the fix
    it yields the construction's line only. A fix that simply stopped scanning
    would yield NONE, so the exact list is asserted, not its length.
    """
    src = (
        'def test_x():\n'
        '    handler = inspect.getsource(hosted_api._data_sdk)\n'
        '    assert "_make_sdk(" in handler\n'
        '    sdk = hosted_api._make_sdk(namespace="orgA")\n'
        '    return sdk\n'
    )
    assert list(_namespace_literals_in_source(src)) == [(4, "orgA")]


@pytest.mark.parametrize("separator", ["\f", "\x85", "\u2028", "\u2029"])
def test_the_span_table_counts_newlines_only_like_the_tokenizer_does(separator):
    """#13584 review: `splitlines()` is NOT the tokenizer's line count.

    `str.splitlines()` additionally breaks on `\f`, `\x85`, `\u2028`/`\u2029`
    (`\v` and `\x1c`-`\x1e` too, but the tokenizer refuses those outright), while
    `tokenize` numbers physical lines by `\n` alone. One such character inserts a
    phantom row in the offset table, and every span AFTER it is attributed at
    least one character too EARLY. This helper's whole job is removing phantom
    attributions, so its arithmetic must agree with the tokenizer rather than
    with a wider notion of "line".

    DISCRIMINATING: on this source the `splitlines()` table yields
    `["'A'", " 'B", "'B'"]` — a span that starts one character early and a
    second that names the WRONG literal — so the spans are re-sliced to prove
    each one names the token it claims, not merely counted.
    """
    src = (
        "row = 1\n"
        "marker = 'A'\n"
        f"{separator}\n"
        "late = 'B'\n"
        "tail = 'C'\n"
    )
    spans = _string_and_comment_spans(src)
    assert [src[a:b] for a, b in spans] == ["'A'", "'B'", "'C'"], (
        f"span table disagrees with the tokenizer after {separator!r}: "
        f"{[(a, b, src[a:b]) for a, b in spans]}")


def test_namespace_literals_guard_passing_or_routed():
    """Cycle-5 P1-5: every namespace literal in a migrated file is either
    guard-passing (test_/tortoise_test/test- — the hyphenated test-* family
    is SDK-normalized, sdk.py L1115+) or declared in ROUTED_NAMESPACES. A
    new non-test literal reds — the registry's 19-file spread, e2e-900's
    5-file spread, and the team_test-* hyphenated family all trip this until
    routed."""
    violations = []
    for fname, lineno, literal in _sdk_call_namespace_literals():
        if literal.startswith(("test_", "tortoise_test", "test-")):
            continue  # guard-passing (verbatim or SDK-normalized)
        routed = ROUTED_NAMESPACES.get(fname, {}).get(literal)
        if not routed:
            violations.append(f"{fname}:{lineno}: namespace={literal!r}")
    assert not violations, (
        "un-routed non-test namespace literal(s) — rename to a test_* "
        "namespace or declare in ROUTED_NAMESPACES:\n" + "\n".join(violations))


def test_namespace_routing_table_keys_exist():
    """The routing table's file keys must resolve to real test modules."""
    for fname in ROUTED_NAMESPACES:
        assert (_TESTS_ROOT / fname).exists() \
            or (_TESTS_ROOT / "e2e" / fname).exists(), \
            f"ROUTED_NAMESPACES key {fname!r} is not a test module"


def test_select_graph_literals_guard_passing_or_routed():
    """Cycle-6 P2-10: every select_graph("team_*/registry_*") literal in a
    migrated file is ROUTED through the per-test seam, DECLARED
    read-only/unit-mock/endpoint-constrained/test-constructed, or a
    projection-constructed name. A new un-routed site reds — the cycle-6 P2-10
    census becomes executable."""
    violations = []
    for fname, lineno, literal in _select_graph_literals():
        routed = ROUTED_SELECT_GRAPH_SITES.get(fname, {}).get(literal)
        if not routed:
            violations.append(f"{fname}:{lineno}: select_graph({literal})")
    assert not violations, (
        "un-routed select_graph('team_*/registry_*') literal(s) — route "
        "through the per-test seam or declare in ROUTED_SELECT_GRAPH_SITES:\n"
        + "\n".join(violations))


def test_select_graph_routing_table_keys_exist():
    for fname in ROUTED_SELECT_GRAPH_SITES:
        assert (_TESTS_ROOT / fname).exists(), \
            f"ROUTED_SELECT_GRAPH_SITES key {fname!r} is not a test module"


# ── Epic #1647 Task 5 (#1667): embedded_only marker semantics + stems ─────
# Task 5 APPENDS below the Task 7 census guards (above) — the D-2 skip
# mechanism pin + the TEST_NO_REDIRECT_STEMS registry (cycle-2 P2-9).


_REPO_ROOT = _TESTS_ROOT.parent


def test_embedded_only_marker_skips_when_uri_set(monkeypatch):
    # Cycle-5 P2-12: the D-2 skip-mechanism pin. The autouse skip is a
    # conftest hook keyed on the marker; this test drives the hook directly:
    # with URI set, a request carrying `embedded_only` must call pytest.skip
    # with the embedded-only reason (the visible-skip contract — never a
    # silent pass, and never a reason containing the "FalkorDB" substring,
    # which would trip the Task 3 skip-guard). The hook is a named helper
    # `_embedded_only_skip` in conftest so it is testable.
    import types

    from tests._embedded import _embedded_only_skip
    # Divergence from the plan's literal code (review P0): the plan imports
    # from tests.conftest — pytest loads conftest as the top-level `conftest`
    # module, so the namespace-package tests.conftest import is a SECOND
    # module instance that re-executes conftest's top-level code mid-session
    # (overwrites TORTOISE_TEST_SESSION, re-points the journal). The helper
    # lives in tests/_embedded.py — a cached module — so imports resolve
    # without re-execution.
    monkeypatch.setenv("TORTOISE_DB_URI", "docker://:falkordb@localhost:6379")
    seen = {}
    # Divergence from the plan's literal test code: the plan accesses
    # pytest.skip.Exception AFTER monkeypatching pytest.skip with a fake —
    # the attribute no longer exists (AttributeError). Capture the exception
    # class BEFORE the patch; the fake raises the real skip exception so the
    # hook's contract (pytest.skip is the only skip path) is unchanged.
    skip_exc = pytest.skip.Exception

    def _fake_skip(reason, **kw):
        seen["reason"] = reason
        raise skip_exc(reason)

    monkeypatch.setattr(pytest, "skip", _fake_skip)
    fake_request = types.SimpleNamespace(node=types.SimpleNamespace(
        get_closest_marker=lambda name: types.SimpleNamespace()
        if name == "embedded_only" else None))
    with pytest.raises(skip_exc):
        _embedded_only_skip(fake_request)
    assert "embedded-only" in seen["reason"], \
        "skip must carry the embedded-only reason (visible-skip contract)"
    assert "FalkorDB" not in seen["reason"], \
        "reason must not contain the FalkorDB substring (Task 3 guard trip)"


def test_embedded_only_marker_inert_without_uri(monkeypatch):
    # D-2: URI unset (the embedded lane) → the marker is inert — the hook
    # returns without skipping even for a marked request.
    import types

    from tests._embedded import _embedded_only_skip
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    fake_request = types.SimpleNamespace(node=types.SimpleNamespace(
        get_closest_marker=lambda name: types.SimpleNamespace()
        if name == "embedded_only" else None))
    _embedded_only_skip(fake_request)  # must NOT raise / call pytest.skip


def test_no_redirect_stems_exist_as_modules():
    # Cycle-2 P2-9: every TEST_NO_REDIRECT_STEMS entry must resolve to a
    # real test module — a stale/typo'd stem silently fails to exempt.
    from tests._embedded import TEST_NO_REDIRECT_STEMS
    for stem in TEST_NO_REDIRECT_STEMS:
        hit = list((_REPO_ROOT / "tests").glob(f"{stem}.py")) or \
              list((_REPO_ROOT / "tests/bench").glob(f"{stem}.py"))
        assert hit, f"TEST_NO_REDIRECT_STEMS entry {stem!r} is not a test module"


def test_no_redirect_stems_registry_exact():
    # Task 5 pin: the carve-out registry is EXACTLY the 7 plan stems — a
    # new/excised stem is a deliberate epic change (Task 9's carve-out
    # expansion updates this list), never an accidental edit. A carve-out
    # FILE missing its stem silently flips to the server lane at P2.
    # Task 9 (P3): the registry was the FULL 17-file carve-out set at P3
    # (cycle-3 P2-12 count — 7 Task-5 stems + 10 additions; fixtures/
    # redis-guard/* are subprocess scripts, not test modules, and
    # test_smoke_embedded is already one of the 7). Later reconciliations
    # grew it past 17 (graph-integrity + eval_* + longmem additions below,
    # each dated). Mirrors config/ci-surfaces.yml `carve_out:`.
    from tests._embedded import TEST_NO_REDIRECT_STEMS
    expected = frozenset({
        "test_backup_e2e",
        # #13417: the counter/backfill loop builds its own embedded projection by
        # PATH per test, so a URI lane would grade a shared container (#5084).
        # Mirrors config/ci-surfaces.yml `carve_out:` and
        # tests/_embedded.TEST_NO_REDIRECT_STEMS — the three-way mirror.
        "test_13417_vectorless_rows",
        # #13447: the DB-free seam half (a lambda encodes), so it rides the URI-unset
        # carve-out job. Mirrors config/ci-surfaces.yml `carve_out:` and
        # tests/_embedded.TEST_NO_REDIRECT_STEMS — the three-way mirror.
        "test_13447_derived_embedding_seam",
        "test_config",
        "test_embedded_concurrency",
        # #2879: embedded AOF durability drift pin (carve-out — the docker
        # redirect hides the on-disk appendonlydir it measures).
        "test_embedded_durability_claim",
        "test_embedded_lifecycle",
        "test_embedded_lifecycle_fast_close",
        "test_flip_gate",
        "test_guard",
        "test_hard_reject",
        # #4047: both #3845 fork-guard files carry a module-level
        # `pytestmark = pytest.mark.embedded_only` (their subject is the
        # embedded daemon's module-fork wedge) but were absent from
        # carve_out/TEST_NO_REDIRECT_STEMS, so a full selection collected them
        # and every test skipped — a permanently unexecuted gate on main.
        "test_fork_safety_3845",
        "test_fork_slot_wedge_3845",
        "test_hosted_backup",
        "test_migrate_db",
        "test_ops_safety",
        "test_pre_migration_safety",
        "test_projection_lifecycle",
        # #10502: the reaper's PINNED-platform pins. Two read `/proc/<pid>/comm`
        # from a REAL child, so they carry a `sys.platform` skipif and the file is
        # registered in `PLATFORM_GATED_TESTS`; a registered file must be run by
        # the lane that owns `platform-gated.txt` (#4215), so it joins the
        # carve-out. Registered in all three homes: ci-surfaces.yml:carve_out,
        # TEST_NO_REDIRECT_STEMS, and here.
        "test_reap_redislite_orphans",
        "test_17487_entity_linkage",
        "test_reaper",
        "test_reaper_orphan",
        # #2814: authoritative-config durability across rebuild_all (embedded
        # carve-out — see config/ci-surfaces.yml `carve_out:`).
        "test_rebuild_config_preservation",
        # #2792: per-graph storage + stage movement over the embedded
        # EntityMutated journal/rebuild replay (see carve_out).
        "test_pipeline_2792",
        "test_redis_guard",
        "test_smoke_embedded",
        # #3644: the version-window pins construct embedded stores and assert
        # the writer's window semantics; registered in all three homes
        # (ci-surfaces.yml:carve_out, TEST_NO_REDIRECT_STEMS, and here) — PR
        # #8016 code-review ISSUE 2: the file was carve-out-labelled but
        # absent from the two registries.
        "test_source_version_window_3644",
        # 2026-08-28 merge-reconciliation: #1785/#1816 added these three to
        # TEST_NO_REDIRECT_STEMS (eval/graph-integrity carve-outs) — the pin
        # test drifted; aligned here so the repo-wide markers gate passes.
        "test_graph_integrity_gate",
        "test_per_session_census",
        "test_resume_gate_parity",
        # #1928/#1944: the embedded-only eval retry + health suites (no
        # db_uri) belong in the carve-out lane — the docker fast-matrix
        # process exhausts redislite servers as the suite grows
        # (RedisLiteServerStartError).
        "test_eval_ingest_retry",
        "test_eval_resume_retry_failed",
        "test_eval_extraction_health",
        # #2573-restored bge cache + P3 lane flip: longmem eval harness is
        # 100% embedded (_fresh_sdk(tmp_path) only) — its D2-D4 vector-leg
        # asserts are embedded-FalkorDBLite-only; moved to the carve-out
        # lane with the other eval_* suites.
        "test_longmem_runner",
        # #3420 (36fce6431, "bound the embedded DB lane's socket timeout and
        # retry multiplier"): its test module was added to
        # TEST_NO_REDIRECT_STEMS but this pin was not updated, so the
        # repo-wide markers gate red'd on every PR until reconciled here.
        "test_projection_embedded_socket_timeout",
        # 2026-09-18 #4028: the surface half asserts embedded brute-force
        # relevance-floor semantics (the docker sig-A vector branch returns no
        # absolute similarity), so the module joins the carve-out lane —
        # registered in ci-surfaces.yml:carve_out and TEST_NO_REDIRECT_STEMS.
        "test_precision_leak_4028",
        # #3663: the cross-tenant read-isolation proof asserts PRODUCTION
        # graph names (org_{org_id}) on the MCP list_graphs filter, the
        # namespace probe and its opener. The exemption is load-bearing:
        # without it the class-level test redirect would rename path-built
        # graphs to test_<hash>, so under a server URI no production name
        # would exist and those assertions would FAIL — a hard RED, not a false
        # pass. Runs embedded in every lane (same rationale as
        # test_hosted_backup).
        "test_cross_tenant_read_isolation",
        # #4524: the vecf32 overwrite-seam guards assert the EMBEDDED engine's
        # silent vecf32-overwrite behaviour (the server lane lands the same
        # write), so the module joins the carve-out lane — registered in
        # ci-surfaces.yml:carve_out + the core surface and in
        # TEST_NO_REDIRECT_STEMS.
        "test_vecf32_overwrite_seams_4524",
        # #5148: `test_sdk_emit_event_survives_unreachable_seam` is
        # `embedded_only` (it constructs a real embedded store). Without the
        # carve-out routing it is collected by every URI-set lane and skipped
        # via the marker hook — a permanently green, permanently unexecuted
        # gate on main (the #4047/#4524 shape). Registered in all three homes:
        # ci-surfaces.yml:carve_out, TEST_NO_REDIRECT_STEMS, and here.
        "test_write_path_unreachable_seam_5148",
        # #4921: the construct-lock pin builds two REAL embedded servers under
        # a forced check-then-act interleave (one server over one RDB, plus the
        # unguarded red half) and skips under the docker redirect, so the file
        # belongs in the carve-out lane. The third leg of the three-way mirror:
        # config/ci-surfaces.yml:carve_out and TEST_NO_REDIRECT_STEMS already
        # carried the stem (the file would otherwise flip its embedded
        # constructions to the server lane on an out-of-band URI run) — this
        # pin reding on the addition is the pin working as designed, so the
        # stem is DECLARED here rather than exempted.
        "test_4921_construct_lock",
        # #4521: the `_revise_point` guard asserts the EMBEDDED engine's stored
        # type for a revised Point — it reads `typeof()` back off a real embedded
        # store. The module is `embedded_only`, so under a URI the hook SKIPS the
        # whole module (it never runs, and no List is written); a redirected
        # construction would instead run against the server lane, which lands the
        # same `vecf32` write, so the assertion would certify nothing. This is the
        # same rationale registered with the stem in tests/_embedded.py, and the
        # third leg of the three-way mirror: config/ci-surfaces.yml:carve_out and
        # TEST_NO_REDIRECT_STEMS were registered with the PR — this pin reding on
        # the addition is the pin working as designed, so the stem is DECLARED
        # here rather than exempted (the #4921 shape).
        "test_4521_revise_point_embedding",
        # #4520 residual: the module-level `embedded_only` plain-list embedding
        # guard asserts the EMBEDDED engine's stored type (`Vectorf32` -> `List`
        # on a bare `+=` embedding write) and the clear-then-set seam that fixes
        # it, so it reads `typeof()` back off a real embedded store. Under a URI
        # the hook SKIPS the whole module (it never runs); a redirected
        # construction would run against the server lane, which lands the same
        # plain-list write, so the assertion would certify nothing. The third leg
        # of the three-way mirror: config/ci-surfaces.yml:carve_out and
        # TEST_NO_REDIRECT_STEMS already carried the stem — this pin reding on
        # the addition is the pin working as designed, so the stem is DECLARED
        # here rather than exempted (the #4521/#4921 shape).
        "test_update_point_derived_embedding_4520",
        # #7852 W1: the Layer-2 `semantics` write-path guard builds
        # `TortoiseSDK(<tmpfile>)` and drives the real `rebuild_all` replay to
        # prove `derived = replay(journal)` for `direction_basis`. The module
        # carries NO module-level `embedded_only` marker, so the load-bearing
        # reason it needs the exemption is the REDIRECT, not a skip: a URI-set
        # lane would discard the path and connect the construction to the
        # server, so the embedded replay this file exists to prove would never
        # happen. The third leg of the three-way mirror:
        # config/ci-surfaces.yml:carve_out and TEST_NO_REDIRECT_STEMS were
        # registered with the PR — this pin reding on the addition is the pin
        # working as designed, so the stem is DECLARED here rather than
        # exempted (the #4921/#4521 shape, minus their module-level marker).
        "test_semantics_write_path_7852",
        # #7852 v3.25: the four-value direction STORAGE vocabulary. The fixture
        # builds `TortoiseSDK(<tmpfile>)` and reads EP message state off the live
        # graph. As with the W1 entry above, the file carries NO module-level
        # `embedded_only` marker, so the load-bearing reason it needs the
        # exemption is the REDIRECT: a URI-set lane would connect the
        # construction to the server and the embedded assertions would certify a
        # lane the file does not target. The third leg of the three-way mirror:
        # config/ci-surfaces.yml:carve_out and TEST_NO_REDIRECT_STEMS were
        # registered with the PR — this pin reding on the addition is the pin
        # working as designed, so the stem is DECLARED here rather than exempted.
        "test_direction_storage_7852",
        # #6871: the operator's INPUT set (`idx=0` source, `idx>=1` targets) and
        # the canonical evidence read that never surfaces a point as its own
        # supporter. The fixture builds `TortoiseSDK(<tmpfile>)` and the file
        # carries NO module-level `embedded_only` marker, so the load-bearing
        # reason it needs the exemption is the REDIRECT, not a skip: a URI-set
        # lane would connect the construction to the server and the embedded
        # read under test would certify a lane the file does not target. The
        # third leg of the three-way mirror: config/ci-surfaces.yml:carve_out and
        # TEST_NO_REDIRECT_STEMS were registered with the PR — this pin reding
        # on the addition is the pin working as designed, so the stem is
        # DECLARED here rather than exempted.
        "test_6871_operator_input_set",
        # #8316: the VERBATIM (caller-supplied) embedding read seam. The module
        # carries module-level `embedded_only` AND drives a real embedded store,
        # so the exemption's load-bearing reason is the SKIP *and* the REDIRECT:
        # a URI-set lane would either skip every case, or — for the cases that
        # construct `TortoiseSDK(<tmpfile>)` — connect the construction to the
        # server, where the plain-`List` stored shape and the read seam that
        # tolerates it would certify nothing. The third leg of the three-way
        # mirror: config/ci-surfaces.yml:carve_out and TEST_NO_REDIRECT_STEMS
        # were registered with the PR — this pin reding on the addition is the
        # pin working as designed, so the stem is DECLARED here rather than
        # exempted.
        "test_verbatim_embedding_read_8316",
        # #8430 / #8419: the embedding BOUNDARY — the read seam dropping an
        # unreadable stored `List` (#8430) and `_upsert_document` embedding the
        # surface the node holds (#8419). Module-level `embedded_only` AND a real
        # embedded store, so the exemption's load-bearing reason is the SKIP *and*
        # the REDIRECT. The third leg of the three-way mirror:
        # config/ci-surfaces.yml:carve_out and TEST_NO_REDIRECT_STEMS were
        # registered with the PR.
        "test_embedding_boundary_8419_8430",
        # #5097 (lane L5, gate item 2): the capture path's session `:Source`
        # journal carrier. The fixture builds `TortoiseSDK(<tmpfile>)`, captures
        # a session and drives BOTH replay engines (`rebuild()` and
        # `rebuild_all()`) against the embedded store. The module carries NO
        # module-level `embedded_only` marker, so the load-bearing reason it
        # needs the exemption is the REDIRECT: a URI-set lane would discard the
        # path, connect the construction to the server, and the embedded replay
        # this file exists to prove would never happen. (The docker/FalkorDB
        # lane also cannot run it: the server panics in `reply_compact` — same
        # as the sibling `test_rebuild_turn_points_3947`.) The third leg of the
        # three-way mirror: config/ci-surfaces.yml:carve_out and
        # TEST_NO_REDIRECT_STEMS were registered with the PR — this pin reding
        # on the addition is the pin working as designed, so the stem is
        # DECLARED here rather than exempted.
        "test_5097_capture_source_replay",
        # #9350: the capture provenance stamp's journal carrier. The fixtures
        # build `TortoiseSDK(<tmpfile>)` and drive BOTH replay engines
        # (`rebuild()` and `rebuild_all()`) against that embedded store, so the
        # load-bearing reason is the REDIRECT: a URI-set lane would discard the
        # path and connect the construction to the server, and the embedded
        # replay this file exists to prove would never happen. Registered in
        # all three homes — config/ci-surfaces.yml `carve_out:`, the `core`
        # surface row, TEST_NO_REDIRECT_STEMS and this declaration — so the pin
        # reding on the addition is the pin working as designed.
        "test_9350_capture_provenance_journalled",
        # #9451: the capture's ingest instant on a PRE-EXISTING `session:<id>`
        # stub. The fixture builds `TortoiseSDK(<tmpfile>)` by db path and drives
        # BOTH replay engines (`rebuild()` and `rebuild_all()`) against that
        # embedded store, so the load-bearing reason is the REDIRECT: a URI-set
        # lane would discard the path, connect the construction to the server,
        # and the embedded replay this file exists to prove would never happen.
        # Registered in all three homes — config/ci-surfaces.yml `carve_out:`,
        # the `core` surface row, TEST_NO_REDIRECT_STEMS and this declaration —
        # so the pin reding on the addition is the pin working as designed.
        "test_9451_pre_existing_stub_ingest_instant",
        # #8488: the in-process Okapi BM25 lexical arm. The module carries
        # module-level `pytestmark = pytest.mark.embedded_only`, so the
        # exemption's load-bearing reason is the SKIP (a URI-set lane skips
        # every case) *and* the REDIRECT (its fixtures build embedded SDKs and
        # assert the shipped read's own fusion, which a server lane would
        # certify without exercising). The third leg of the three-way mirror:
        # config/ci-surfaces.yml:carve_out and TEST_NO_REDIRECT_STEMS were
        # registered with the PR — this pin reding on the addition is the pin
        # working as designed, so the stem is DECLARED here rather than
        # exempted.
        "test_bm25_lexical_8488",
        # #10122: the Point `name` advisory (a stored-but-unfindable identifier)
        # and the FTS-gap evidence. The module carries module-level
        # `pytestmark = pytest.mark.embedded_only` — the lane the defect was
        # MEASURED on — so the exemption's load-bearing reason is the SKIP (a
        # URI-set lane skips every case) *and* the REDIRECT (each case builds an
        # embedded `TortoiseSDK(tmp_path)`; a server lane would certify the
        # advisory against a graph the file does not target). The third leg of
        # the three-way mirror: config/ci-surfaces.yml:carve_out and
        # TEST_NO_REDIRECT_STEMS were registered with the change — this pin
        # reding on the addition is the pin working as designed, so the stem is
        # DECLARED here rather than exempted.
        "test_10122_point_name_not_indexed",
        # #9209: the write handle's NON-CYPHER verbs. The suite's
        # `sdk_with_journal` fixture asserts `proj._is_embedded` and counts
        # real nodes on that embedded projection, and the module carries
        # module-level `pytestmark = pytest.mark.embedded_only`, so the
        # exemption's load-bearing reason is the SKIP *and* the REDIRECT: an
        # explicit `db_path` is NOT enough on its own — `FalkorProjection`'s
        # URI-aware test redirect (`explicit_path and TORTOISE_DB_URI and
        # TORTOISE_TEST_MODE == "1" and not exempt`) nulls the path and
        # renames the graph, so `_is_embedded` is False and 42 of the suite's
        # 70 cases ERROR before `yield` (MEASURED at the registration-less
        # head on a private lane container: `28 passed, 42 errors`). The third
        # leg of the three-way mirror: config/ci-surfaces.yml:carve_out and
        # TEST_NO_REDIRECT_STEMS were registered with the PR — this pin reding
        # on the addition is the pin working as designed, so the stem is
        # DECLARED here rather than exempted.
        "test_9209_handle_non_cypher_wipe",
        # #9189 (§17.2): the record↔cache observer's journal-backed arm builds a
        # FRESH embedded projection (`tests._embedded.fresh_embedded_proj`) and
        # binds a journal to it, because §17.1's refusal arm does not exist on
        # the server lane. The file carries NO module-level `embedded_only`
        # marker — the single embedded case is marked at the test — so the
        # load-bearing reason it needs the exemption is the REDIRECT: a URI-set
        # lane would discard the path, connect the construction to the server,
        # and the refusal/count pair this file exists to prove would certify a
        # lane it does not target. The third leg of the three-way mirror:
        # config/ci-surfaces.yml:carve_out and TEST_NO_REDIRECT_STEMS were
        # registered with the PR — this pin reding on the addition is the pin
        # working as designed, so the stem is DECLARED here rather than
        # exempted.
        "test_record_reconcile_trigger",
        # #5140: the behavioural `ingestedAt` file. It carries NO module-level
        # `embedded_only` marker, so the load-bearing reason it needs the
        # exemption is the REDIRECT: every test builds its own
        # `FalkorProjection(<mkdtemp>/t.db, graph_name="test")` and asserts the
        # `objectType='Document'` event branch's write on THAT graph — a URI-set
        # lane would discard the path, connect the construction to the server,
        # and the minted-node `ingestedAt` it exists to prove would certify a
        # lane (and a graph) it does not target. The third leg of the
        # three-way mirror: config/ci-surfaces.yml:carve_out and
        # TEST_NO_REDIRECT_STEMS were registered with the PR — this pin reding
        # on the addition is the pin working as designed, so the stem is
        # DECLARED here rather than exempted.
        "test_document_source_ingested_at_5140",
        # #9639: DECLARED, and the honest reason is that the exemption is INERT here — this file
        # constructs no projection at all (it drives tools/install-ci-runner-x64.sh as a
        # subprocess in a hermetic env), so no redirect can flip anything. It is in the set only
        # because `carve_out:` and this tuple are ONE set in two homes
        # (test_ci_selection.py::test_carve_out_mirrors_test_no_redirect_stems), and the file is a
        # carve-out member because the URI-unset leg is its natural home. Do not read this entry as
        # an embedded-construction claim: there is none to make.
        "test_ci_runner_x64_install",
        # #9018: the RUNNER TOOL CONTRACT probe — same shape as the line above, so the same
        # honest reason. It drives `.github/scripts/runner-tools.sh` as a subprocess against a
        # stub binary and a locally built tarball, and constructs no projection, so the
        # exemption is INERT here. The entry exists because `carve_out:` and this tuple are ONE
        # set in two homes, and the file is a carve-out member because the URI-unset leg is its
        # natural home (it needs no graph). Not an embedded-construction claim — there is none.
        "test_runner_tool_contract",
        # #15267 A: THE FORK-PR POOL GUARD — same shape as the two lines above, so the same honest
        # reason. It parses `.github/workflows` with PyYAML and constructs no projection, so the
        # exemption is INERT here; the entry exists because `carve_out:` and this tuple are ONE set
        # in two homes, and the file is a carve-out member because the URI-unset leg is its natural
        # home (it needs no graph). Not an embedded-construction claim — there is none.
        "test_fork_pr_pool_guard",
        # CLI-extraction lane (#9915): the suite's `TestWriterContract` builds
        # per-test embedded SDKs from `TORTOISE_DB_PATH` in namespace
        # `cliex-contract` — not guard-passing — so the load-bearing reason is
        # the REDIRECT: a URI-set lane would flip those constructions onto the
        # shared `tortoise_test_matrix` instance (#5084 class) and certify a
        # lane the suite does not target. Registered in all three homes —
        # config/ci-surfaces.yml `carve_out:`, the `core` surface row,
        # TEST_NO_REDIRECT_STEMS and this declaration — so the pin reding on
        # the addition is the pin working as designed.
        "test_cli_extraction",
        # #9963: the MECHANISM leg of the #7852 triple at the `create_operator`
        # write door. The fixture builds `TortoiseSDK(<tmpfile>)` and reads the
        # stored `op_type` back off the graph, so a URI-set lane would redirect
        # the construction to the server. Registered in all THREE homes —
        # config/ci-surfaces.yml:carve_out, TEST_NO_REDIRECT_STEMS and this
        # declaration — and this pin is the one that caught the omission: the
        # first registration pass added the other two and missed this, reding
        # `test-slow (c)` at edd8f7ee (the pin working as designed).
        "test_mechanism_write_path_9963",
        # #12067: the closed mechanism set (IMPL / NAND / coherence) and the
        # write-door refusal of a pair carrying two of them. The `sdk` fixture
        # builds `TortoiseSDK(db_path=<tmp_path>/mech.db)` and the pins read the
        # stored mechanism back off that graph, so a URI-set lane would discard
        # the path and grade a server this test never seeded. The file carries
        # NO module-level `embedded_only` marker, so the load-bearing reason is
        # the REDIRECT, not a skip. Registered in all THREE homes —
        # config/ci-surfaces.yml:carve_out, TEST_NO_REDIRECT_STEMS and this
        # declaration — and this pin is the one that caught the omission: the
        # first registration pass added the other two and missed this, which is
        # the pin working as designed (the #9963 shape, one commit later).
        "test_12067_three_mechanisms",
        # #3590 round-5 review F3: the minted-identity acceptance pins build
        # `TortoiseSDK(<tmp_path>/t.db, event_log_path=…)` BY DB PATH and drive
        # `rebuild_all(...)` against that store, so a URI-set lane would discard
        # the path and connect the construction to the server — the
        # `rebuild == live` replay this file exists to prove would certify a
        # lane the file does not target. The file carries NO module-level
        # `embedded_only` marker, so the load-bearing reason is the REDIRECT, not
        # a skip. Registered in all THREE homes — config/ci-surfaces.yml
        # `carve_out:`, TEST_NO_REDIRECT_STEMS and this declaration — so the pin
        # redin on the addition is the pin working as designed.
        "test_3590_minted_identity_acceptance",
        # #10121: the recency-tie pins construct per-test embedded SDKs from a
        # tmpfile path and read the tie ORDER back off them, so the module-level
        # `embedded_only` marker is load-bearing and the file belongs in the
        # URI-unset carve-out lane. Caught by the SOURCE-SCAN half of
        # `test_module_level_embedded_only_modules_are_carve_out` while the file
        # was registered in `surfaces:` alone: it was collected by every URI-set
        # lane and every case SKIPPED — a permanently green, permanently
        # unexecuted gate (the #4047/#4524 shape). Registered in all three homes
        # — config/ci-surfaces.yml `carve_out:`, TEST_NO_REDIRECT_STEMS and this
        # declaration — so the pin reding on the addition is the pin working as
        # designed.
        "test_10121_recency_tie",
        # #11083: the per-pack relation census's `written` column, measured over a
        # real store. The fixture builds `TortoiseSDK(<tmpfile>)`, injects it as
        # the probe's SDK, and reads the graph back off that store, so a URI-set
        # lane would redirect the construction and the read-back assertion — the
        # only one that can catch a lie ABOUT THE GRAPH — would be gone.
        # Registered in all three homes (config/ci-surfaces.yml `carve_out:`,
        # TEST_NO_REDIRECT_STEMS, and this declaration); this pin is the one that
        # caught the omission, reding `test-slow (b)` at 9b2851b72b because the
        # other two homes were registered and this one was not.
        "test_pack_logic_writeprobe_11083",
        # #8099 (epic #2080 W4 phase 2; the why half of #2081's indicator 2):
        # the dream-cycle precompute of why-blocks and the push path that reads
        # them. Every case builds a PATH-built store
        # (`TortoiseSDK(<tmpdir>/test.db)`) and asserts on it — `_fresh_sdk`
        # even wipes it — and the module carries module-level
        # `pytestmark = pytest.mark.embedded_only`, so the exemption's
        # load-bearing reason is the SKIP *and* the REDIRECT: an explicit
        # `db_path` alone does NOT win (the #9209 finding), so a URI-set lane
        # would point the wipe and the snapshot counts at a shared server
        # graph. Registered in all three homes — config/ci-surfaces.yml
        # `carve_out:`, TEST_NO_REDIRECT_STEMS and this declaration — so the pin
        # reding on the addition is the pin working as designed.
        "test_why_snapshot_8099",
        # #13224: the cold-embedder WRITE BOUND (`encode_for_row(bounded=True)`'s ceiling on
        # the WAIT, the replay-scope exemption, the once-per-process cold-write report).
        # Every case builds a `TortoiseSDK(<tmp_path>)` path store and reads the graph back
        # off it, and the end-to-end arm drives `tests.test_hosted_api.client` (embedded
        # registry), so the load-bearing reason is the REDIRECT: a URI-set lane would discard
        # the path and connect the construction to the server, grading a graph this file never
        # seeded. The module carries NO module-level `embedded_only` marker. Registered in all
        # THREE homes — config/ci-surfaces.yml `carve_out:`, TEST_NO_REDIRECT_STEMS and this
        # declaration — so the pin reding on the addition is the pin working as designed.
        "test_13224_cold_embedder_write_bound",
        # #13528: the READ-side twin of the row above — a read must not spend its
        # budget acquiring the COLD embedder (`EmbeddingModel.await_read_ready_reason`).
        # Same load-bearing reason: every case builds a `TortoiseSDK(<tmp_path>)` path
        # store, so a URI-set lane would discard the path and grade a graph this file
        # never seeded, and the cold-window assertions would then measure the server's
        # warm embedder instead of the decline they exist to observe. The module carries
        # NO module-level `embedded_only` marker. Registered in all THREE homes —
        # config/ci-surfaces.yml `carve_out:`, TEST_NO_REDIRECT_STEMS and this
        # declaration.
        "test_13528_read_never_blocks_on_embedder",
        # #14853: the search door's supersede-order proof, which builds its OWN
        # embedded SDK per test (`tempfile.mkdtemp` + `TortoiseSDK(<that db_path>, …)`).
        # The module carries module-level `pytestmark = pytest.mark.embedded_only`, so
        # the load-bearing reason is BOTH the SKIP (a URI-set lane skips every case
        # while the run reports green) and the REDIRECT (its fixtures build embedded
        # SDKs by path, which a server lane would discard). The third leg of the
        # three-way mirror: config/ci-surfaces.yml:carve_out and
        # TEST_NO_REDIRECT_STEMS were NOT registered with that PR — only its `core`
        # row and its timing weight — so a full selection red this pin. Declared here
        # because the pin reding on the addition is the pin working as designed.
        "test_14853_search_door",
        # #16682 (Wave 3C.1): per-test embedded `TortoiseSDK(db_path=…)` stores
        # in a non-guard-passing namespace (`team-w3c1`); a URI-set lane would
        # discard the path and redirect constructions onto the shared server
        # graph (#5084 class). Registered in all THREE homes —
        # config/ci-surfaces.yml `carve_out:`, TEST_NO_REDIRECT_STEMS, and here.
        "test_16682_canonical_drift",
        # #17489: canonical drift live-writer/normalization embedded stores in
        # namespace team-17489; registered in all THREE homes.
        "test_17489_canonical_drift_live",
        # #16978: per-test embedded `TortoiseSDK(db_path=…)` stores under a fixed
        # `team-16978` namespace; a URI-set lane would redirect those constructions
        # onto the shared server graph (#5084 class). Registered in all THREE homes —
        # config/ci-surfaces.yml `carve_out:`, TEST_NO_REDIRECT_STEMS, and here.
        "test_16978_session_ep_visibility",
    })
    assert frozenset(TEST_NO_REDIRECT_STEMS) == expected, (
        "TEST_NO_REDIRECT_STEMS drifted from the pinned carve-out stems "
        "(17 at Task-9 P3; dated reconciliations grew the set): "
        f"{sorted(frozenset(TEST_NO_REDIRECT_STEMS) ^ expected)}")


def test_no_carve_out_imports_test_helpers():
    # Cycle-4 P1-4 guard: _caller_test_stem() keys on the NEAREST test_
    # frame — a carve-out file constructing through tests/test_helpers.py
    # would resolve to stem "test_helpers" (not its own exempted stem), so
    # its redirect exemption silently never fires. Assert no carve-out
    # module (a TEST_NO_REDIRECT_STEMS entry) imports it.
    from tests._embedded import TEST_NO_REDIRECT_STEMS
    for stem in TEST_NO_REDIRECT_STEMS:
        for p in list((_REPO_ROOT / "tests").glob(f"{stem}.py")) \
                + list((_REPO_ROOT / "tests/bench").glob(f"{stem}.py")):
            src = p.read_text()
            assert "test_helpers" not in src, \
                f"carve-out {stem} imports test_helpers — loses its stem exemption (P1-4)"


def test_embedded_only_marked_tests_registered():
    # D-2=A pin: the 3 busy-error tests carry the embedded_only marker in
    # their source — a dropped/renamed mark silently runs them on the
    # server lane where busy-error semantics differ (they would fail, not
    # skip). test_audit's mark is parametrize-level: only the (d) busy case
    # skips, the CLI error-path siblings run on both lanes.
    needles = {
        "test_audit.py": "pytest.param(\"embedded_busy\", "
                         "marks=pytest.mark.embedded_only)",
        "test_pack_state.py": "@pytest.mark.embedded_only",
        "test_index_directory.py": "@pytest.mark.embedded_only",
    }
    for fname, needle in needles.items():
        src = (_TESTS_ROOT / fname).read_text(encoding="utf-8")
        assert needle in src, \
            f"{fname} lost its embedded_only mark (D-2=A)"


_MARKER_NAME = "embedded_only"


def _folded_str(node):
    """The string a constant expression folds to, or None.

    `getattr(pytest.mark, "embedded" + "_only")` builds a string pytest resolves
    to the marker, so the name has to be folded before it can be compared.
    Handles plain constants, `+` chains of them, and an f-string with no
    interpolation.
    """
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _folded_str(node.left), _folded_str(node.right)
        return None if left is None or right is None else left + right
    if isinstance(node, ast.JoinedStr):
        parts = [_folded_str(v) for v in node.values]
        return None if any(p is None for p in parts) else "".join(parts)
    return None


def _marker_key(node, aliases: dict, seen: tuple = ()) -> str | None:
    """The string an access key denotes, when that string is statically known.

    The key of `getattr(pytest.mark, <key>)` / `pytest.mark[<key>]` is usually a
    literal, but a module-level constant is just as static: `MARKER =
    "embedded_only"` then `getattr(pytest.mark, MARKER)` marks the module, and
    the name resolves through the same alias map the mark expressions use.
    """
    folded = _folded_str(node)
    if folded is not None:
        return folded
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        # `_folded_str` folds literals only; a chain built from module constants
        # (`MARKER = PREFIX + "_only"`) is just as static, so resolve each side.
        left = _marker_key(node.left, aliases, seen)
        right = _marker_key(node.right, aliases, seen)
        return None if left is None or right is None else left + right
    if isinstance(node, (ast.Tuple, ast.List)) and len(node.elts) == 1:
        # `K = ("embedded_only",)` / `for K in ("embedded_only",):`
        return _marker_key(node.elts[0], aliases, seen)
    if isinstance(node, ast.Name) and node.id not in seen:
        for value in aliases.get(node.id, ()):
            got = _marker_key(value, aliases, (*seen, node.id))
            if got is not None:
                return got
    return None


def _mentions_marker(node, aliases: dict, seen: tuple = ()) -> bool:
    """True when an expression may reference the embedded_only marker.

    A whole-subtree walk, not a shape match. pytest accepts the mark in a list,
    a tuple, a set, a conditional expression, a starred expansion, a subscript,
    a comprehension or a concatenation, and any of those may nest it
    arbitrarily — a hand-written unwrapper that enumerates the shapes it knows
    leaves whichever form nobody thought of silently unguarded, which is exactly
    the failure this guard exists to catch. A bare name met ANYWHERE inside the
    expression is resolved through `aliases` (a container can hide the mark one
    hop down: `marks = [mark]`).

    The marker name is accepted as a STRING only where a string is the access
    key — `getattr(pytest.mark, "embedded_only")` and
    `pytest.mark["embedded_only"]` — because matching the bare token anywhere
    would red on prose that merely shares the word
    (`reason="embedded_only"`), and a red on a module that is not embedded-only
    asks for a registration that would move a server-lane test file into the
    URI-unset carve-out job.

    `seen` breaks alias cycles; a name already visited is not re-entered.
    """
    for sub in ast.walk(node):
        if isinstance(sub, ast.Attribute) and sub.attr == _MARKER_NAME:
            return True
        if isinstance(sub, ast.Subscript) \
                and _marker_key(sub.slice, aliases) == _MARKER_NAME:
            return True
        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) \
                and sub.func.id == "getattr" \
                and any(_marker_key(a, aliases) == _MARKER_NAME
                        for a in sub.args[1:]):
            return True
        if (isinstance(sub, ast.Name) and sub.id not in seen
                and aliases.get(sub.id)
                and any(_references_embedded_only(v, aliases, (*seen, sub.id))
                        for v in aliases[sub.id])):
            return True
    return False


def _bound_names(target) -> list:
    """Names bound by an assignment or loop target, flattening tuple unpacking.

    `globals()["pytestmark"] = ...` (and the `locals()` spelling) binds the
    module global too, so a subscript assignment whose key folds to a string
    counts as binding that name.
    """
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        return [n for el in target.elts for n in _bound_names(el)]
    if isinstance(target, ast.Starred):
        return _bound_names(target.value)
    if isinstance(target, ast.Subscript):
        base = target.value
        if isinstance(base, ast.Call) and isinstance(base.func, ast.Name) \
                and base.func.id in ("globals", "locals"):
            name = _folded_str(target.slice)
            return [name] if name else []
    return []


def _references_embedded_only(expr, aliases: dict, seen: tuple = ()) -> bool:
    """True when a module-scope value may BE the embedded_only marker.

    Conservative by construction. A bare Name is resolved through the aliases
    bound BEFORE the point of use (Python runs top to bottom); anything else is
    accepted if the marker is mentioned anywhere inside it. Prose does not
    match: the token inside a docstring or a `skipif(reason=...)` string is an
    ast.Constant holding the whole sentence, not one equal to the bare name.

    `aliases` maps a name to every value bound to it so far, so a name rebound
    in a branch counts as marked if ANY of its bindings is. `seen` breaks alias
    cycles. Both choices, and the subtree walk above, err toward a false RED —
    a false RED costs one line of registration, a false GREEN is the silent
    collect-and-skip hole.

    OUT of contract — a mark constructed at runtime (returned by a helper, read
    off a config object): this is a source scan, not an interpreter.
    """
    if isinstance(expr, ast.Name):
        if expr.id in seen:
            return False
        return any(_references_embedded_only(v, aliases, (*seen, expr.id))
                   for v in aliases.get(expr.id, ()))
    return _mentions_marker(expr, aliases, seen)


# Module-scope compound statements: a mark set inside one of these IS a
# module-level mark, so the walk descends into them. FunctionDef / ClassDef
# bodies are NOT module scope (a mark set there does not mark the module), so
# the walk stops at them.
#
# The walk is a conservative OVER-APPROXIMATION: it also descends into branches
# that cannot execute (`if False:`), where pytest would not see the mark. That
# direction is deliberate — a false RED costs an unnecessary registration, a
# false GREEN is the silent-collect-and-skip hole this guard exists to close —
# and it is not detectable without evaluating conditions.
_COMPOUND_STMTS = tuple(
    c for c in (ast.If, ast.Try, ast.For, ast.While, ast.With,
                ast.AsyncFor, ast.AsyncWith, ast.Match,
                getattr(ast, "TryStar", None))
    if c is not None)


def _iter_module_scope(stmts):
    """Yield module-scope statements, descending into nested compound bodies."""
    for node in stmts:
        yield node
        if not isinstance(node, _COMPOUND_STMTS):
            continue
        # Read every container defensively: `match` is in _COMPOUND_STMTS but
        # carries only `cases`, and only `try` carries `handlers`/`finalbody`.
        yield from _iter_module_scope(getattr(node, "body", None) or [])
        for handler in getattr(node, "handlers", None) or []:
            yield from _iter_module_scope(handler.body)
        # `match` stores its bodies per case, not in `body`/`orelse`.
        for case in getattr(node, "cases", None) or []:
            yield from _iter_module_scope(case.body)
        yield from _iter_module_scope(getattr(node, "orelse", None) or [])
        yield from _iter_module_scope(getattr(node, "finalbody", None) or [])


def _module_level_embedded_only(tree) -> bool:
    """True when the module sets `pytestmark` to the embedded_only marker.

    Every module-scope assignment to `pytestmark` counts — not only the first
    (`pytestmark = pytest.mark.slow` then a later
    `pytestmark = pytest.mark.embedded_only` marks the whole module) and not
    only a bare one (a mark inside an `if`/`try`/`match` body at module scope
    marks it too). `+=` counts as well.

    Aliases are bound IN SOURCE ORDER: Python runs top to bottom, so a name
    assigned after the `pytestmark` line cannot have been its value, while a
    name bound in several places keeps every prior binding (see
    `_references_embedded_only`). Tuple/list unpacking and `for` targets bind
    names too and are recorded.

    A module-scope `pytestmark` that references the marker is enough to red even
    when a LATER assignment overrides it back off — the same conservative
    direction as a branch that cannot execute. Both are false REDs by
    construction, and both are cheaper than a silent miss.

    Two module-scope bindings cannot be read from here at all — a walrus in a
    condition (`if (pytestmark := ...):`) and an import
    (`from _marks import pytestmark`) — so they count as marked: the value is
    unknowable at scan time, and the conservative direction is a red.
    """
    aliases: dict[str, list] = {}
    for node in _iter_module_scope(tree.body):
        targets: list = []
        if isinstance(node, ast.AnnAssign):
            targets, value = [node.target], node.value
        elif isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AugAssign):
            targets, value = [node.target], node.value
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            # `for _m in [pytest.mark.embedded_only]:` binds `_m` before any
            # later use, so the loop's iterable is the alias's value.
            targets, value = [node.target], node.iter
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            # The value lives in another module — unknowable here.
            if any((a.asname or a.name) == "pytestmark" for a in node.names):
                return True
            continue
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) \
                and any(kw.arg == "pytestmark" for kw in node.value.keywords):
            # `globals().update(pytestmark=...)` — bound through a call, so the
            # value cannot be read here; unknowable counts as marked.
            return True
        else:
            continue
        if value is None:
            continue
        names = [n for t in targets for n in _bound_names(t)]
        if "pytestmark" in names and _references_embedded_only(value, aliases):
            return True
        for name in names:
            aliases.setdefault(name, []).append(value)

    # A walrus binds mid-expression, not through a statement target.
    for node in ast.walk(tree):
        if isinstance(node, ast.NamedExpr) \
                and isinstance(node.target, ast.Name) \
                and node.target.id == "pytestmark" \
                and _references_embedded_only(node.value, aliases):
            return True
    return False


def _modules_with_module_level_embedded_only(
    registered: set[str], *, root: Path | None = None,
) -> list[str]:
    """The SOURCE-SCAN half of the carve-out guard: unregistered modules that
    bind a module-level `embedded_only` pytestmark anywhere on disk.

    Factored out of the test so the #9017 pre-filter below is exercised
    END-TO-END by a test, not just described in a comment. The first cut of
    #9017 pinned the filter with an assertion over the spelling battery that
    hard-coded the token, so reverting the filter to `embedded_only` left every
    test green — a pin that could not fail (review cycle 2, P1-A).

    The universe mirrors pytest's own collection: BOTH default `python_files`
    patterns (`test_*.py` and `*_test.py`) — a marker module named the second
    way is collected and skipped exactly the same. Skips key on real path
    PARTS: a substring test over the whole absolute path would step over a
    collected file under a directory that merely contains ".venv".
    """
    root = _TESTS_ROOT if root is None else root
    rel_base = _REPO_ROOT if root == _TESTS_ROOT else root.parent
    offenders: list[str] = []
    skip_parts = {"__pycache__", ".venv", ".git", "node_modules"}
    for path in sorted(root.rglob("*.py")):
        if not (path.name.startswith("test_") or path.name.endswith("_test.py")):
            continue
        if skip_parts & set(path.relative_to(root).parts):
            continue
        # parse BYTES: ast honours a PEP 263 coding declaration, so a latin-1
        # module (importable, collected) is read rather than skipped by a utf-8
        # decode error. An UNREADABLE file still raises, exactly as before #9017
        # — this scan must not convert a read failure into a silent pass.
        raw = path.read_bytes()
        # #9017: skip the parse for a file that cannot bind a module-level
        # `pytestmark`. The token is `pytestmark`, NOT the marker name, because
        # `_module_level_embedded_only` deliberately returns True for shapes that
        # never spell the marker: an IMPORT (`from _marks import pytestmark`), a
        # call binding (`globals().update(pytestmark=...)`), and a marker name
        # built by concatenation (`getattr(pytest.mark, P + '_only')`).
        # Filtering on `embedded_only` would drop those three and turn a
        # deliberate red into a silent green — the hole this guard exists to
        # close (#3845). Every return-True path in the detector needs
        # `pytestmark` in source, so it is the token that is invariant: 74 of the
        # scan's 1,064 files carry it, 23 carry the marker. Measured in the
        # suite 2026-10-18: this test 9.07s -> 0.73s CPU.
        if b"pytestmark" not in raw:
            continue
        try:
            tree = ast.parse(raw)
        except (SyntaxError, UnicodeDecodeError, ValueError):
            continue  # not importable source; pytest would not collect it either
        if _module_level_embedded_only(tree) and path.stem not in registered:
            offenders.append(str(path.relative_to(rel_base)))
    return offenders


def test_module_level_embedded_only_modules_are_carve_out(request):
    # #4047: it is the MODULE-level form of the marker that can go silent.
    # `@pytest.mark.embedded_only` on one test skips that test under a URI and
    # the file's other tests still run on the docker legs — a docker-leg half
    # is the design (test_audit's CLI error-path siblings, etc.).
    # `pytestmark = pytest.mark.embedded_only` skips the WHOLE module, so such
    # a module is only ever executed if it is routed to the URI-unset carve-out
    # job; if it is not registered it is collected on the docker legs, skipped
    # there, and the run reports GREEN while skipping every test in it. Both
    # #3845 fork guards were in exactly that state (#3845's evidence never ran
    # on a full selection) and nothing red'd, because the exact-set pin below
    # compares the registry to a literal and was in agreement with it.
    #
    # Two halves, because they cover different populations and fail differently:
    #   EXACT — every module pytest actually collected in this session. pytest
    #     has already imported them, so we read what `pytestmark` EVALUATED to
    #     (conditionals, aliases, comprehensions, getattr: all resolved by the
    #     interpreter). No guessing, no false verdicts.
    #   SOURCE SCAN — every test module on disk. Catches a module that this
    #     session did not collect (a docs-only or surface-scoped selection) and
    #     is deliberately conservative, so it can over-report.
    from tests._embedded import TEST_NO_REDIRECT_STEMS
    registered = set(TEST_NO_REDIRECT_STEMS)

    # ── EXACT ────────────────────────────────────────────────────────────────
    exact = []
    visited = set()
    for item in request.session.items:
        mod = item.getparent(pytest.Module)
        if mod is None or mod.nodeid in visited:
            continue
        visited.add(mod.nodeid)
        marks = getattr(getattr(mod, "obj", None), "pytestmark", None)
        if marks is None:
            continue
        marks = marks if isinstance(marks, (list, tuple)) else [marks]
        if "embedded_only" in {getattr(m, "name", None) for m in marks} \
                and Path(str(mod.path)).stem not in registered:
            exact.append(mod.nodeid)

    # ── SOURCE SCAN ─────────────────────────────────────────────────────────
    offenders = _modules_with_module_level_embedded_only(registered)
    assert not exact, (
        "a test module in this session carries a module-level embedded_only "
        "pytestmark but is not in the carve-out registry — it is collected here "
        "and every test in it is skipped, so the run is green without "
        "executing; register the stem in tests/_embedded.py "
        f"TEST_NO_REDIRECT_STEMS AND config/ci-surfaces.yml `carve_out:`: {exact}")
    assert not offenders, (
        "module-level `pytestmark = pytest.mark.embedded_only` outside the "
        "carve-out registry — a full selection collects these and reports "
        "them green while skipping every test in them; register the stem in "
        "tests/_embedded.py TEST_NO_REDIRECT_STEMS AND "
        f"config/ci-surfaces.yml `carve_out:`: {offenders}")


def test_session_token_present_and_hex12_during_docker_session(monkeypatch):
    # Cycle-4 P2-14: mid-session TEST_SESSION mutation would strand this
    # session's graphs (journal filename + derived names key off the ORIGINAL
    # value; Task 1's no-mutation probe covers drift, this covers presence/
    # shape on docker lanes). Only asserted when the URI is actually set
    # (the docker-half session shape) — embedded sessions need no token.
    # Cycle-5 P2-1: the shape is 12 hex (48 bits), was 8 hex.
    import os
    import re
    if not os.environ.get("TORTOISE_DB_URI"):
        pytest.skip("no docker session — token not required")
    assert re.fullmatch(r"[0-9a-f]{12}", os.environ.get("TORTOISE_TEST_SESSION", "")), \
        "docker session must carry TORTOISE_TEST_SESSION = 12 hex (conftest export)"


# ── Epic #1647 Task 10 (P4, plan-review P1-9): URI-required enforcement ──
def test_p4_uri_required_enforcement(monkeypatch):
    """The P4 enforcement (conftest session-start): a URI-less run fails
    UNLESS TORTOISE_TEST_CARVE_OUT=1 is set. Driven through the named helper
    in tests/_embedded.py (the session fixture is autouse and cannot be
    exercised directly; the tests.conftest import would re-execute conftest's
    top-level code). The URI gate is SUPPORTED-URI (is_db_uri) — a
    set-but-unsupported value never redirects, so it must not satisfy the
    enforcement (symmetry with the E2E-6 tripwire's EXPECT_URI handling)."""
    from tests._embedded import _assert_p4_uri_required
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.delenv("TORTOISE_TEST_CARVE_OUT", raising=False)
    with pytest.raises(pytest.fail.Exception, match="TORTOISE_DB_URI"):
        _assert_p4_uri_required()
    # carve-out opt-in passes URI-less
    monkeypatch.setenv("TORTOISE_TEST_CARVE_OUT", "1")
    _assert_p4_uri_required()
    # a SUPPORTED URI passes even without the carve-out flag
    monkeypatch.setenv(
        "TORTOISE_DB_URI",
        "docker://:falkordb@localhost:6379/tortoise_test_matrix")
    _assert_p4_uri_required()
    # a set-but-UNSUPPORTED URI does NOT satisfy the enforcement (it would
    # never redirect — migrated files would run embedded)
    monkeypatch.setenv("TORTOISE_DB_URI", "postgres://x@y/z")
    monkeypatch.delenv("TORTOISE_TEST_CARVE_OUT", raising=False)
    with pytest.raises(pytest.fail.Exception, match="TORTOISE_DB_URI"):
        _assert_p4_uri_required()
    # ... but CARVE_OUT=1 still opts the operator out of the URI-less shape
    monkeypatch.setenv("TORTOISE_TEST_CARVE_OUT", "1")
    _assert_p4_uri_required()


# ── #6073: the wedged-runtime tripwire ─────────────────────────────────────
# REPLY vs SILENCE is the distinction that matters: a reply of any kind (even
# a rejection) proves the runtime is up, and only the absence of one is the
# wedge. The socket-driven tests below pin that against real loopback peers.
@pytest.fixture
def _silent_listener():
    """Loopback TCP server that ACCEPTS the connection and never answers —
    the #6073 signature. Yields its port."""
    import socket
    import threading
    import time

    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    held = []

    def run():
        try:
            srv.settimeout(10.0)
            while True:
                conn, _ = srv.accept()
                held.append(conn)
                time.sleep(10.0)  # accepted, then silence
        except Exception:  # server lifetime ends with the test
            pass

    threading.Thread(target=run, daemon=True).start()
    try:
        yield srv.getsockname()[1]
    finally:
        for c in held:
            with contextlib.suppress(Exception):
                c.close()
        srv.close()


def test_probe_reports_silence_as_the_wedge(monkeypatch, _silent_listener):
    """Connected, then no reply ever → the wedge signature."""
    import time

    import tests._embedded as emb
    monkeypatch.setenv(
        "TORTOISE_DB_URI", f"docker://:@127.0.0.1:{_silent_listener}/g")
    t0 = time.monotonic()
    assert emb._probe_configured_db(0.5, 1) == "silent"
    elapsed = time.monotonic() - t0
    # The configured timeout is HONOURED — the probe is a bare socket, not a
    # client library whose handshake pays the timeout once per round trip.
    # Generous bound (10x the 0.5s this call should take) so a loaded box
    # cannot flake it.
    assert elapsed < 5.0, f"probe overran its bound: {elapsed:.2f}s"


def test_probe_treats_any_reply_as_alive(monkeypatch):
    """A rejection is still a REPLY — the runtime is up, so it is not a wedge.

    This is why the probe needs no credential: a server that demands auth
    answers `-NOAUTH`, and any bytes back prove it is alive. Reporting that
    as a wedge would send the reader after the wrong root.
    """
    import socket
    import threading

    import tests._embedded as emb

    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)

    def run():
        try:
            srv.settimeout(10.0)
            while True:
                conn, _ = srv.accept()
                with contextlib.suppress(Exception):
                    conn.sendall(b"-NOAUTH Authentication required.\r\n")
        except Exception:
            pass

    threading.Thread(target=run, daemon=True).start()
    try:
        monkeypatch.setenv(
            "TORTOISE_DB_URI",
            f"docker://:secret@127.0.0.1:{srv.getsockname()[1]}/g")
        assert emb._probe_configured_db(0.5, 1) is None
    finally:
        srv.close()


def test_probe_reports_a_refused_port_as_unreachable(monkeypatch):
    """A URI pointing at nothing is a different diagnosis from a wedge."""
    import socket

    import tests._embedded as emb

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    free_port = probe.getsockname()[1]
    probe.close()  # bound then released: nothing listens now
    monkeypatch.setenv("TORTOISE_DB_URI", f"docker://:@127.0.0.1:{free_port}/g")
    assert emb._probe_configured_db(0.5, 1) == "unreachable"


def test_wedged_runtime_fails_the_session_unmistakably(monkeypatch):
    """The failure messages are distinct, loud, and leak no credential."""
    import tests._embedded as emb

    monkeypatch.setenv("TORTOISE_DB_URI", "docker://:topsecret@127.0.0.1:16379/g")
    monkeypatch.setattr(emb, "_probe_configured_db", lambda t, a: "silent")
    with pytest.raises(pytest.fail.Exception) as exc:
        emb._assert_configured_db_answers(will_connect=True)
    msg = str(exc.value)
    assert "did not answer a PING" in msg
    assert "THIS IS NOT YOUR DIFF" in msg and "#6073" in msg
    assert "127.0.0.1:16379" in msg        # names the target it measured
    assert "topsecret" not in msg           # ... and never the credential
    # The measured window is stated, and the escape hatch for a
    # healthy-but-BUSY runtime is in the message: without it a reader who is
    # merely hitting a slow server has no way to tell the two apart.
    assert "TORTOISE_TEST_DB_PROBE_TIMEOUT_S" in msg

    monkeypatch.setattr(emb, "_probe_configured_db", lambda t, a: "unreachable")
    with pytest.raises(pytest.fail.Exception) as exc2:
        emb._assert_configured_db_answers(will_connect=True)
    assert "did not answer a PING" not in str(exc2.value)  # a different diagnosis


def test_malformed_port_fails_cleanly_without_echoing_the_uri(monkeypatch):
    """A non-numeric port must not become a credential leak.

    `urlparse(...).port` raises ValueError whose pytest locals render the
    whole ParseResult — including the password. The probe must return a
    verdict instead of letting that escape (#3039 credential class).
    """
    import tests._embedded as emb

    monkeypatch.setenv(
        "TORTOISE_DB_URI", "docker://:topsecret@127.0.0.1:notaport/g")
    assert emb._probe_configured_db(0.5, 1) == "malformed"
    with pytest.raises(pytest.fail.Exception) as exc:
        emb._assert_configured_db_answers(will_connect=True)
    msg = str(exc.value)
    assert "malformed port" in msg and "THIS IS NOT YOUR DIFF" in msg
    assert "topsecret" not in msg and "notaport" not in msg


def test_failure_frame_holds_no_credential(monkeypatch):
    """No frame pytest would RENDER may hold the credential in its locals.

    `--showlocals` renders every local of every frame in the traceback, so
    checking the message text is not enough. The walk covers CALLER frames
    too — an exception's traceback starts at the outermost frame and
    `tb_next` descends into the callees — which is why the call is routed
    through a `wrapper` that reproduces the real caller's statement order
    (probe first, URI binding after). The caller frame therefore appears in
    the walk but holds no credential, and `uri` being absent from it is
    asserted explicitly.

    Scope note: this covers the frames that REACH the traceback. A helper
    that returns normally (e.g. `_probe_configured_db`) is never in it, so a
    credential in its locals is not what this asserts — and not what
    `--showlocals` renders either.
    """
    import os

    import tests._embedded as emb

    monkeypatch.setenv(
        "TORTOISE_DB_URI", "docker://:topsecret@127.0.0.1:notaport/g")

    def wrapper():  # mirrors the real caller's statement ORDER
        emb._assert_configured_db_answers(will_connect=True)
        uri = os.environ.get("TORTOISE_DB_URI", "")  # never reached
        assert uri

    # A plain try/except rather than pytest.raises: the exception object is
    # bound directly here, so the walk below needs no intermediary.
    caught: BaseException | None = None
    try:
        wrapper()
    except BaseException as err:
        caught = err
    assert caught is not None, "the probe was expected to fail"
    seen = []
    frame = caught.__traceback__
    while frame is not None:
        for name, value in list(frame.tb_frame.f_locals.items()):
            seen.append((frame.tb_frame.f_code.co_name, name))
            assert "topsecret" not in repr(value), f"{name!r} leaks it"
        frame = frame.tb_next
    # Non-vacuity: the walk really did visit the caller frame. It holds no
    # credential because the probe FAILED BEFORE the binding — which is the
    # invariant (and why the AST guard below exists as well).
    assert ("wrapper", "uri") not in seen, "wrapper bound uri before failing"
    assert any(name == "wrapper" for name, _ in seen), "walk missed the caller"


def test_probe_timeout_env_is_garbage_safe(monkeypatch):
    """An unusable override must not raise, nor disarm the probe.

    `settimeout(0)` is NON-BLOCKING, so a zero override would report a wedged
    server as merely unreachable — the wrong-root diagnosis this probe exists
    to prevent. A negative one raised ValueError at session start.
    """
    import tests._embedded as emb

    for bad in ("abc", "-1", "-0.5", "0", "0.0", "inf", "nan", ""):
        monkeypatch.setenv("TORTOISE_TEST_DB_PROBE_TIMEOUT_S", bad)
        assert emb._probe_timeout_s() == emb._DB_PROBE_TIMEOUT_S, bad
    monkeypatch.setenv("TORTOISE_TEST_DB_PROBE_TIMEOUT_S", "2.5")
    assert emb._probe_timeout_s() == 2.5
    # The explicit parameter must be sanitized the same way: `settimeout(-1)`
    # raises inside the probe, whose `parsed` local carries the credential.
    assert emb._sanitize_timeout(-1) == emb._DB_PROBE_TIMEOUT_S
    assert emb._sanitize_timeout(0) == emb._DB_PROBE_TIMEOUT_S
    assert emb._sanitize_timeout(None) == emb._DB_PROBE_TIMEOUT_S
    assert emb._sanitize_timeout(1.5) == 1.5


def test_probe_runs_before_any_local_can_hold_the_uri():
    """`_assert_configured_db_answers()` must be the FIRST statement.

    The credential leak this guards lives in the CALLER's frame —
    `_assert_backend_identity` binds `uri = os.environ.get("TORTOISE_DB_URI",
    "")` — and `--showlocals` renders every local of every frame. Failing
    before that binding is what keeps the password out of the report, and the
    ordering is the only thing asserting it: a traceback walk cannot be relied
    on here, because a test that calls the helper directly never puts that
    frame on the stack at all.
    """
    import ast

    src = (Path(__file__).parent / "conftest.py").read_text()
    tree = ast.parse(src)
    fn = next(
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_assert_backend_identity"
    )
    first = fn.body[1] if isinstance(fn.body[0], ast.Expr) else fn.body[0]
    assert isinstance(first, ast.Expr) and isinstance(first.value, ast.Call), \
        "the probe must be a bare call, as the first statement of the body"
    assert getattr(first.value.func, "id", None) == \
        "_assert_configured_db_answers", \
        "a statement runs before the probe — if it binds the URI, " \
        "--showlocals will render its password"
    # ... and it must pass the SHARED gate, not a constant: two gates that can
    # disagree are how the probe came to preempt the locality refusal.
    kw = {k.arg: k.value for k in first.value.keywords}
    assert "will_connect" in kw, "the probe must be told whether the session connects"
    assert "_session_will_connect" in ast.dump(kw["will_connect"]), \
        "the caller must pass conftest's shared gate, not its own copy"


def test_probe_is_inert_when_the_caller_declines(monkeypatch):
    """``will_connect=False`` must mean NO probe.

    The caller decides whether the session will connect at all (a non-loopback
    URI is refused on locality grounds without any I/O, #1647 E2E-6, and that
    refusal is the more precise diagnosis). The helper must not reach for the
    network once told no. The session-level behaviour — the refusal message
    itself — is pinned by `tests/test_tripwire.py`.
    """
    import tests._embedded as emb

    def _boom(timeout_s, attempts):  # pragma: no cover - must not be reached
        raise AssertionError("probed although the caller said the session won't")

    monkeypatch.setattr(emb, "_probe_configured_db", _boom)
    monkeypatch.setenv("TORTOISE_DB_URI", "docker://:pw@db.internal.example.com:6379/g")
    emb._assert_configured_db_answers(will_connect=False)


def test_probe_runs_when_the_caller_says_the_session_connects(monkeypatch):
    """``will_connect=True`` must mean the target IS probed.

    With `TORTOISE_TEST_ALLOW_REMOTE=1` the session connects to a non-loopback
    target; skipping the probe there would resurrect the bare
    `redis.exceptions.TimeoutError` this change exists to remove.
    """
    import tests._embedded as emb

    calls = []
    monkeypatch.setattr(
        emb, "_probe_configured_db", lambda t, a: calls.append((t, a)) or None)
    monkeypatch.setenv("TORTOISE_DB_URI", "redis://:pw@db.internal.example.com:6379/0")
    emb._assert_configured_db_answers(will_connect=True)
    assert calls, "a target the session connects to must still be probed"


def test_probe_is_inert_without_a_supported_uri(monkeypatch):
    """The embedded/carve-out lanes do no network I/O here."""
    import tests._embedded as emb

    def _boom(timeout_s, attempts):  # pragma: no cover - must not be reached
        raise AssertionError("probed without a configured URI")

    monkeypatch.setattr(emb, "_probe_configured_db", _boom)
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    emb._assert_configured_db_answers(will_connect=True)
    monkeypatch.setenv("TORTOISE_DB_URI", "postgres://x@y/z")  # unsupported
    emb._assert_configured_db_answers(will_connect=True)


# ── #4164: the marked tests must be SELECTED BY THE MARKER in CI ────────────
# ── #4164: the marked tests must be SELECTED BY THE MARKER in CI ────────────
# pytest flags that SUBTRACT from a selection, or execute nothing at all. Every
# spelling argparse accepts is refused: attached short (`-kslow`), `=`-joined
# long (`--deselect=x`), and the space form.
_NARROWING_FLAGS = (
    "-k", "--deselect", "--ignore", "--ignore-glob", "--last-failed", "--lf",
    "--failed-first", "--new-first", "--stepwise", "--collect-only", "--co",
    "--setup-only", "--setup-plan", "--fixtures")


def _is_narrowing(arg: str) -> bool:
    """Whether a pytest argument narrows (or empties) the selected set."""
    for flag in _NARROWING_FLAGS:
        if arg == flag or arg.startswith(flag + "="):
            return True
        # attached short-option value: `-kslow` IS `-k slow` to argparse (a
        # bare `--keep…` must not match `-k`, hence the single-dash test)
        if flag.startswith("-") and not flag.startswith("--") \
                and arg.startswith(flag) and len(arg) > len(flag):
            return True
    return False


def test_ci_runs_the_embedded_only_marker_selection():
    """The embedded_only-marked tests must be selected BY THE MARKER, not by a
    hand-written list.

    #4164: the job that runs them URI-less (`test-d14-hosted-api`) selected
    `tests/test_hosted_api.py -k "concurrent_first_calls or …"` — a hand list
    of the five D14 guards (#2188). A hand list can only cover the marks
    someone remembered, and the rest were collected-and-skipped on every
    docker leg (the autouse D-2 hook) and executed nowhere: the marked tests
    in test_audit, test_export_delete, test_index_directory, test_indexes,
    test_lme_m6_evidence, test_onboard_prompt_ref, test_pack_state and
    test_session_extraction_modes. Selecting `-m embedded_only` over `tests/`
    cannot drift — any new marked test, in any file, in any of the three mark
    forms (per-test decorator, class-level, class-body `pytestmark`) is picked
    up by the next run with no edit here.

    Pinned as the PROPERTY (a marker-driven selection exists, in a URI-less
    CARVE_OUT job), never as the job's name or its step text — the job is free
    to be renamed, and the count of marked tests is free to grow.
    """
    import yaml

    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load(
        (root / ".github" / "workflows" / "python-ci.yml").read_text())
    assert isinstance(workflow, dict), "python-ci.yml did not parse as a mapping"

    def _steps(job: dict) -> list[dict]:
        return list(job.get("steps") or [])

    marker_selections = []
    for job_name, job in (workflow.get("jobs") or {}).items():
        job_env = dict(workflow.get("env") or {})
        job_env.update(job.get("env") or {})
        for step in _steps(job):
            run = step.get("run") or ""
            # the STEP's own env counts too: a URI declared on the step (or
            # exported inline in the run) leaks exactly as one on the job does
            step_env = dict(job_env)
            step_env.update(step.get("env") or {})
            # Read EVERY shell segment of the run — a marker selection may be
            # the second command in a block, and the marker selection is
            # identified per segment: `pytest`-ish words elsewhere (a
            # `tee /tmp/pytest-d14.log`, a comment) do not carry the marker
            # and are therefore never read as arguments. A quoted `-m
            # "embedded_only"` is the same selection, so it is normalized
            # rather than being a false red.
            for segment in re.split(r"\|\||&&|[|;]", run.replace("\\\n", " ")):
                if not re.search(r"-m\s+[\"']?embedded_only[\"']?", segment):
                    continue
                marker_selections.append((job_name, step_env, segment, run))

    assert marker_selections, (
        "no CI job runs `pytest -m embedded_only` — the marked tests are then "
        "executed only where a hand-written list happens to name them, which "
        "is the #4164 defect (silently skipped everywhere else)")

    for job_name, step_env, run, whole_step in marker_selections:
        assert "TORTOISE_DB_URI" not in step_env, (
            f"{job_name}: the embedded_only marker selection must run with "
            "TORTOISE_DB_URI UNSET — with a supported URI the autouse D-2 "
            "hook skips every marked test, so the job would report a silent "
            "all-skip (the workflow-level, job-level AND step-level env are "
            "all checked)")
        assert not re.search(r"\bTORTOISE_DB_URI\s*=", whole_step), (
            f"{job_name}: the marker selection must not export "
            "TORTOISE_DB_URI inline (`VAR=… pytest`) — same silent all-skip")
        assert step_env.get("TORTOISE_TEST_CARVE_OUT") == "1", (
            f"{job_name}: a URI-less run needs TORTOISE_TEST_CARVE_OUT=1 "
            "(epic #1647 P4 — default pytest fails without one of the two)")
        # a step that selects by marker but ALSO names test files is a hand
        # list wearing a marker flag — the marker flag alone does not make it
        # drift-free. `-m embedded_only tests/` scans the tree; `-m
        # embedded_only tests/test_hosted_api.py` is the #2188 shape with one
        # more flag, and the next marked test in another file stays dark.
        #
        # Everything below reads PYTEST's own arguments of THIS segment: the
        # shell wrapper's flags are not pytest's (`timeout -s INT -k 10 15m`
        # carries a `-k` that kills the process, not a test filter).
        #
        # The invocation is matched as a PATTERN, not as a bare token: the
        # attached spelling `python -mpytest` is valid and yields no `pytest`
        # token, which would skip every check below — a fail-OPEN, the one
        # direction a guard may never take. No invocation but a marker present
        # is therefore an assertion failure, not a `continue`.
        invocation = re.search(
            r"\bpython[0-9.]*\s+-m\s*pytest\b|\bpytest\b", run)
        assert invocation is not None, (
            f"{job_name}: the embedded_only marker appears in a run block with "
            f"no recognisable pytest invocation — this guard cannot read it, "
            f"and silence is not an option: {run[:200]!r}")
        args = run[invocation.end():].split()

        def _bare(token: str) -> str:
            """The token without shell quoting — `"tests/x.py"` IS `tests/x.py`."""
            return token.replace('"', "").replace("'", "")

        # (a nodeid's PATH half counts: `--deselect tests/x.py::SomeClass`
        # names a test file while ending in a class name — a documented way to
        # drop one marked test that neither the file check below nor the
        # runtime floor would notice)
        named = [a for a in args if _bare(a).split("::", 1)[0].endswith(".py")]
        assert not named, (
            f"{job_name}: the marker selection must scan the test TREE, not "
            f"name test files — that is a hand list with a marker flag, and "
            f"the next marked test elsewhere stays dark: {named}")
        # nor may it be NARROWED after being selected — a narrowing flag
        # subtracts from the marked set exactly as a hand list would, and a
        # single subtracted test usually stays above the runtime floor, so
        # nothing else would report it. Every spelling argparse accepts is
        # refused: attached short (`-kslow`), `=`-joined long (`--deselect=x`),
        # and the space form. The list is the pytest surface that can SUBTRACT
        # from a selection or execute nothing — not just the two flags this
        # step happens to avoid today (`--collect-only` and friends leave the
        # job green with nothing run, which the floor only catches when it is
        # total).
        narrowing = [a for a in args if _is_narrowing(a)]
        assert not narrowing, (
            f"{job_name}: the marker selection must not be narrowed by "
            f"{narrowing} — a subtracted marked test runs nowhere, which is "
            f"the #4164 defect behind a normal pytest flag")
        # and the `-m` value must be EXACTLY the marker: `-m "embedded_only and
        # not slow"` is an expression that narrows the set while still
        # containing the token this test searches for. The value is read with
        # a quote-aware pattern — a whitespace split would stop at the first
        # word of a quoted expression and call the rest unrelated arguments.
        pytest_text = " ".join(args)
        marker_exprs = [
            match.group(1).strip("\"'")
            for match in re.finditer(r"-m\s+(\"[^\"]*\"|'[^']*'|\S+)", pytest_text)]
        assert marker_exprs, (
            f"{job_name}: could not read the -m value of the marker "
            f"selection: {run[:120]!r}")
        for expr in marker_exprs:
            assert expr == "embedded_only", (
                f"{job_name}: the marker selection must be exactly "
                f"`-m embedded_only`, not the expression {expr!r} — an "
                f"expression selects a subset, and the rest run nowhere")
        assert any(_bare(a).rstrip("/") in {"tests", "tests/.", "./tests"}
                   for a in args), (
            f"{job_name}: the marker selection must target the tests tree "
            f"(`tests/` as a pytest argument, not a word in the surrounding "
            f"prose): {run[:120]!r}")


# ── platform-gated tests: evidence CI can never execute ─────────────────────
# A test skipped by a PLATFORM gate is invisible in a green run: the job passes
# and nothing in the result says the gate did not execute. #4162 is the case
# that matters — `tests/test_fork_safety_3845.py`'s producer + mutation-proof
# pair, which is dev-machine evidence ONLY because the hazard it reproduces
# belongs to macOS libsystem.
#
# The gate is not a defect and must not be "fixed" by loosening it: a fork that
# lands while libc's process-global timezone rwlock is held wedges the child on
# darwin, and does NOT on glibc or musl. Measured 2026-09-19 (#4162), same
# mechanism (owned zone file, mtime bumped before every call, six spinning
# threads, then fork):
#     macOS (libsystem, clang)   -> WEDGED on the first fork
#     glibc 2.36 (debian bookworm) -> 20/20 children completed
#     musl (alpine)                -> 20/20 children completed
# So no Linux job can produce this evidence, and a "Linux variant" would be
# testing a different mechanism — not a mutation proof for the #3845 fix.
#
# Declared boundary: what the scan above does NOT see, so the registry reads
# as the floor it is. A platform-conditional `os.name`/`sysconfig` check; a
# `collect_ignore` written through `globals()[…]`; a platform value computed at
# runtime; a helper that early-returns so its test passes vacuously; a skip mark
# imported from a module the scan does not read; and any spelling nobody has
# written yet — which is why the guard's last resort is a runtime check (see
# #4215) rather than this list getting longer. Those are recorded here rather
# than guessed at.
#
# What this registry buys: a platform gate cannot be added silently in the
# shapes the scan reads — a skip-like call naming the platform, a skip-like call
# or a test definition under a condition that names the platform (whichever
# container the condition is written in), and the `skipif(...)` calls that are
# the idiomatic spellings in both pytest and unittest. Declared OUT of the
# scan's reach, deliberately: a helper that early-returns so its test passes
# vacuously (there is no call to recognise), a platform value computed at
# runtime, and a skip mark defined in another file and imported
# (`from helpers import macos_only`) — a mark imported from a module the scan
# does not read is invisible to it. (`conftest.py` IS read, so a mark defined
# there is covered.) Those are recorded here rather than guessed at — the
# registry is a floor, not a proof.
PLATFORM_GATED_TESTS: dict[str, str] = {
    "test_17487_entity_linkage.py": (
        "Linux CI runs the capped Splink worker and checks its protocol. Other hosts "
        "cannot verify the Linux CPU affinity, RLIMIT_AS and KiB peak RSS contract."
    ),
    "test_reap_redislite_orphans.py": (
        "#10502/#16275. Seven tests here carry a `sys.platform` skipif, in three "
        "dependency classes. Two are Linux-only because they read "
        "`/proc/<pid>/comm` and `/proc/<pid>/cmdline` from a REAL child "
        "process — that is how the wrapper-exec'd `argc == 1` shape is proved "
        "end-to-end (`test_a_real_argv0_wrapper_process_is_enumerated`) and how a "
        "non-UTF-8 `comm` is proved not to abort the scan "
        "(`test_a_non_utf8_process_name_cannot_kill_the_run`). One, "
        "`test_argv0_stand_in_selection_rejects_both_hazards`, never reads "
        "`/proc`: it pins the two guards of `_argv0_stand_in_source()`, which "
        "needs a candidate that is BOTH a real shell and a plain ELF regular "
        "file — macOS ships Mach-O and has no `/bin/dash`, so the helper would "
        "refuse and red there, and the row skips instead. Four are Linux-only "
        "#16275 same-view proof fixtures: "
        "`test_a_live_peer_behind_a_caller_relative_path_is_kept_and_answers`, "
        "`test_legitimate_same_view_reap_actions_use_descriptor_sink_selectively`, "
        "`test_a_link_inserted_between_decision_and_action_blocks_delivery`, and "
        "`test_cli_apply_reaps_only_proven_local_fixture_with_inert_sink` (they "
        "inventory real `/proc/<pid>` processes and collect namespace, opened-root "
        "mount-ID and path-walk evidence). Every CI job is "
        "ubuntu-latest, so CI DOES execute all seven; what no CI job executes is "
        "the same two shapes on a host without `/proc`, i.e. the `ps -eo "
        "pid=,comm=,args=` identity branch — and, from the second class, the two "
        "guards that row pins are pinned only on a box that can supply a "
        "plain-ELF shell. That branch has seam-level tests only "
        "(`test_the_ps_branch_identifies_by_comm_and_parses_every_shape`, which "
        "forces `_iter_proc_inventory` onto it with a synthetic `ps` snapshot): "
        "the parsing and the census arithmetic are pinned, but the real macOS "
        "observation is not, so a green Linux leg says nothing about a macOS "
        "runner's view of the same servers. (#14287 review: this entry read 'Two "
        "tests here are Linux-only … because they read /proc', which the third, "
        "non-`/proc` gate made false. The registry is keyed by FILE — a second "
        "gated test in a registered file is covered by the entry already there — "
        "so nothing scans the count or the reasons and this sentence is the only "
        "place that carries them.)"
    ),
    "test_fork_safety_3845.py": (
        "#3845 producer + MUTATION PROOF. `_build_holder()` skips unless "
        "sys.platform == 'darwin', and every CI job is Linux (11 `ubuntu-latest`, "
        "2 `ubuntu-24.04`), "
        "so `test_fork_child_does_not_hang_with_the_production_config` (the "
        "fix) and `test_without_the_fix_the_same_race_hangs_a_child` (the "
        "mutation that proves it) execute on a dev-machine macOS run only. "
        "CI still runs this file's other two tests "
        "(`test_embedded_choke_point_runs_at_the_proven_fork_safe_level`, "
        "`test_env_override_is_honoured_and_loud`), so a green carve-out leg "
        "means 'the choke point is wired', NEVER 'the fork hazard is "
        "reproduced here'. The provenance of that gap is measured, not "
        "assumed — see the table above."
    ),
}


def _call_name(func) -> str:
    """`pytest.skipif` / `skip` / `unittest.SkipTest` -> the bare name."""
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


# Every spelling that makes a test not run, in the case each library uses:
# `pytest.skip`/`skipif`/`importorskip`/`xfail` and `unittest.skipIf`/
# `skipUnless`/`SkipTest`. Compared case-folded, so `skipIf` is `skipif`.
_SKIP_LIKE_NAMES = frozenset({
    "skip", "skipif", "skipunless", "skiptest", "importorskip", "xfail",
})


def _skip_kind(func, aliases=None) -> str | None:
    """What this callable is, or None.

    A callable can also arrive under another name — `skipper = pytest.skip`,
    `from pytest import skip as s`, `getattr(pytest, "skip")`, and (for a mark)
    `skipper = pytest.mark.skipif` — and a gate spelled that way is the same
    gate. The RESOLVED name is returned, not the surface one, because a caller
    has to know whether it is a `skipif` (whose first argument is a condition)
    or a `skip` (whose arguments are messages).
    """
    name = _call_name(func)
    if name.casefold() in _SKIP_LIKE_NAMES:
        return name.casefold()
    if aliases and name in aliases:
        return aliases[name]
    if isinstance(func, ast.Call) and _call_name(func.func) == "partial" \
            and func.args:
        # `macos_only = functools.partial(pytest.mark.skipif, reason="macOS")`
        # then `@macos_only(sys.platform != "darwin")` is the same gate.
        return _skip_kind(func.args[0], aliases)
    if isinstance(func, ast.Call) and _call_name(func.func) == "getattr" \
            and len(func.args) == 2 \
            and isinstance(func.args[1], ast.Constant) \
            and isinstance(func.args[1].value, str):
        kind = func.args[1].value.casefold()
        if kind in _SKIP_LIKE_NAMES:
            return kind
    return None


def _is_skip_like(func, aliases=None) -> bool:
    return _skip_kind(func, aliases) is not None


# The spellings whose first positional argument is a CONDITION, not a message:
# `skipif(cond, reason)` versus `skip(msg)`. They are the only ones where a
# string literal is a condition, so they are the only ones where the string
# route applies — `pytest.skip("… on this platform.")` is prose.
_SKIPIF_NAMES = frozenset({"skipif", "skipunless"})


# A parametrization whose argument list is platform-conditional is a gate with
# no skip call: an empty parameter set makes pytest SKIP the test.
_PARAMETRIZE_NAMES = frozenset({"parametrize", "fixture"})


# A collection hook or `collect_ignore` target that filters on the platform is
# the same hole with no skip call at all: the test is not skipped, it is never
# collected, and the run is green.
_COLLECT_EXCLUSION_HOOKS = frozenset({
    "pytest_ignore_collect", "pytest_collection_modifyitems",
})


def _has_skip_mark(node, aliases=None) -> bool:
    """Whether a skip-like callable or mark appears anywhere in this subtree.

    A binding is not a call: `pytestmark = pytest.mark.skip`,
    `pytestmark = [pytest.mark.skip]`, and
    `pytestmark = pytest.mark.skip if <condition> else []` are the same gate
    written three ways, and only the first was visible to a call scan.
    """
    return any(_skip_kind(sub, aliases) is not None for sub in ast.walk(node))


def _skip_names(tree) -> dict[str, str]:
    """Module-scope names bound to a skip-like callable -> its resolved kind."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in ("pytest", "unittest"):
            for alias in node.names:
                if alias.name.casefold() in _SKIP_LIKE_NAMES:
                    aliases[alias.asname or alias.name] = alias.name.casefold()
    for node in _iter_module_scope(getattr(tree, "body", None) or []):
        targets, value = None, None
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        if targets is None or value is None:
            continue
        kind = _skip_kind(value, aliases)
        if kind is not None:
            for target in targets:
                if isinstance(target, ast.Name):
                    aliases[target.id] = kind
    return aliases


# Names that mean the platform, as (the `sys` module, a platform VALUE, the
# `platform` module). Each is a set because any of them can be imported under
# another name — `import sys as s`, `from sys import platform as plat`,
# `import platform as p` — and an alias is not a weaker gate.
_DEFAULT_PLATFORM_NAMES = ({"sys"}, {"platform"}, {"platform"})


def _mentions_platform(node, platform_names=None, strings=True) -> bool:
    """Whether an expression refers to the platform.

    Four ways, in the order they are written: `sys.platform` (or its `sys`
    alias); the bare name `platform` (which means a value only when it came
    from `sys`, alias included); a `platform.<attr>` module query —
    `platform.system() != "Darwin"` is the stdlib spelling of the same gate;
    and a STRING condition that names it, because pytest's documented form is
    `@pytest.mark.skipif("sys.platform != 'darwin'")` — a static literal a
    source scan can read, unlike a computed value.

    The module-query and string routes are deliberately over-inclusive: a
    non-platform call that happens to mention `platform`
    (`platform.python_version()`) also matches, and costs one line of
    registration. The opposite direction — missing a gate, and leaving a test
    that runs nowhere with a green job — is the hole this exists to close.

    `strings=False` turns the string route off, for the positions where a
    literal is prose rather than a condition: `reason="runs on every
    platform."` is not a gate, and pytest's documented string condition
    `skipif("sys.platform != 'darwin'")` is.
    """
    sys_names, value_names, module_names = platform_names \
        if platform_names is not None else _DEFAULT_PLATFORM_NAMES
    for sub in ast.walk(node):
        if isinstance(sub, ast.Attribute) and sub.attr == "platform" \
                and isinstance(sub.value, ast.Name) \
                and sub.value.id in sys_names:
            return True
        if isinstance(sub, ast.Attribute) \
                and isinstance(sub.value, ast.Name) \
                and sub.value.id in module_names:
            return True
        # `from sys import platform`, or a module-level alias derived from it
        # (`IS_DARWIN = sys.platform == "darwin"`)
        if isinstance(sub, ast.Name) and sub.id in value_names:
            return True
        if strings and isinstance(sub, ast.Constant) \
                and isinstance(sub.value, str) \
                and ("sys.platform" in sub.value or "platform." in sub.value):
            return True
        # `getattr(sys, "platform")` — the attribute named by a literal.
        if isinstance(sub, ast.Call) and _call_name(sub.func) == "getattr" \
                and len(sub.args) == 2 \
                and isinstance(sub.args[0], ast.Name) \
                and sub.args[0].id in sys_names \
                and isinstance(sub.args[1], ast.Constant) \
                and sub.args[1].value == "platform":
            return True
    return False


def _platform_aliases(tree):
    """What means "the platform" in this file, under whatever names.

    Bound names are collected, not just the `sys`/`platform` literals: a module
    imported under another name is the same module, and a module-level alias
    (`IS_DARWIN = sys.platform == "darwin"`) is the same gate written twice.
    """
    sys_names, value_names, module_names = ({"sys"}, {"platform"}, {"platform"})
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "sys":
                    sys_names.add(alias.asname or alias.name)
                elif alias.name == "platform":
                    module_names.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "sys":
            for alias in node.names:
                if alias.name == "platform":
                    value_names.add(alias.asname or alias.name)
    names = (sys_names, value_names, module_names)
    for node in _iter_module_scope(getattr(tree, "body", None) or []):
        targets, value = None, None
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        if targets and value is not None and _mentions_platform(value, names):
            value_names.update(t.id for t in targets if isinstance(t, ast.Name))
    return names


def _under_platform_condition(node, parents, platform_names) -> bool:
    """Whether `node` sits under a condition that names the platform.

    Ancestor walk instead of a fixed list of container shapes: an earlier
    version enumerated `ast.If` and was defeated three times in a row by the
    spellings nobody had thought of — a decorator, then the stdlib's
    case-sensitive `skipIf`, then `match`/`BoolOp`/`IfExp`. The container a
    condition is written in is not the interesting part; *that it is a platform
    condition* is.
    """
    cur = parents.get(node)
    while cur is not None:
        if isinstance(cur, (ast.If, ast.While, ast.IfExp)):
            if _mentions_platform(cur.test, platform_names):
                return True
        elif isinstance(cur, ast.BoolOp):
            # `sys.platform == "darwin" or pytest.skip("macOS only")`
            if _mentions_platform(cur, platform_names):
                return True
        elif isinstance(cur, ast.Match) \
                and _mentions_platform(cur.subject, platform_names):
            # `match sys.platform:` + a `case _:` that skips
            return True
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
            break  # a condition in another function is another function's gate
        cur = parents.get(cur)
    return False


# The token `_platform_gates` pre-filters on (#9017). A named constant, not a
# literal inside the function, so `test_every_gated_spelling_carries_the_scan_
# prefilter_token` pins the SAME object the scan uses — a pin that compares the
# battery to its own literal cannot fail when the scan's token changes.
_PLATFORM_GATE_TOKEN = b"platform"


def _platform_gates(path: Path) -> list[str]:
    """Names of test files that are dev-machine-only evidence.

    A file is gated if, anywhere in its source:
      * a skip-like call names the platform in its own arguments — the
        `@pytest.mark.skipif(sys.platform …)` decorator,
        `pytestmark = pytest.mark.skipif(…)`, `unittest.skipIf`/
        `skipUnless`/`SkipTest` (names compared case-folded), `importorskip`;
      * a skip-like call sits under a condition that names the platform,
        whichever container the condition is written in (`if`, `match`, a
        boolean short-circuit, a conditional expression);
      * a test function is DEFINED under such a condition, so it is never
        collected off that platform — a gate with no skip call at all;
      * a COLLECTION EXCLUSION is applied under such a condition — a
        module-level `collect_ignore`/`collect_ignore_glob` target, or a
        `pytest_ignore_collect`/`pytest_collection_modifyitems` hook that
        mentions the platform. The test is not skipped, it is never collected,
        and the run is green;
      * a whole-module skip is BOUND under such a condition (`pytestmark =
        pytest.mark.skip` has no call for a skip scan to find), or a
        parametrization is platform-conditional (`parametrize`/`fixture`
        with an argument naming the platform), since an empty parameter set
        skips the test rather than running it.

    Naming the platform includes `from sys import platform`, a one-hop module
    alias (`IS_DARWIN = sys.platform == "darwin"`), an import under another
    name (`import sys as s`, `from sys import platform as plat`), a
    `platform.<attr>` module query, and pytest's string condition
    (`skipif("sys.platform != 'darwin'")`).

    Deliberately over-inclusive where it is unsure: the module query and the
    string condition count as naming the platform (`platform.system() !=
    "Darwin"` is the stdlib spelling of the same gate), so a non-platform
    condition that merely mentions `platform` can red this and want a one-line
    registration. That direction is chosen: a false red costs a line, a false
    green leaves tests running nowhere under a job that looks healthy.

    Unreadable source yields no gates rather than an exception: a file pytest
    cannot parse cannot be collected either, so the suite is already red.

    #9017: a file whose bytes do not contain `platform` is skipped WITHOUT a
    parse. Every gate this scanner can see names the platform and every
    spelling of that naming carries the literal token: `sys.platform`,
    `from sys import platform as …`, `import platform as p`,
    `getattr(sys, "platform")`, and the string form
    `skipif("sys.platform != 'darwin'")`. The battery below
    (`_PLATFORM_GATE_SPELLINGS`) asserts that property for every spelling it
    knows — including the one that must stay UNFLAGGED but still mentions the
    platform — so a future spelling that does NOT carry the token reds the
    suite instead of being silently filtered out here. The filter is worth it:
    the scan's universe is 1,068 files and 59 of them mention the platform, so
    it skips 83% of the run time (measured 2026-10-18: the prefiltered and
    prefilter-free scanners agree gate-for-gate over all 1,068 files, at 27.22s
    vs 4.57s CPU; in the suite `test_platform_gated_tests_are_registered` went
    23.24s -> 3.66s CPU).
    """
    raw = path.read_bytes()
    if _PLATFORM_GATE_TOKEN not in raw:
        return []
    try:
        tree = ast.parse(raw)
    except (SyntaxError, UnicodeDecodeError):
        return []
    platform_names = _platform_aliases(tree)
    skip_names = _skip_names(tree)
    parents = {child: parent for parent in ast.walk(tree)
               for child in ast.iter_child_nodes(parent)}
    try:
        relative = path.resolve().relative_to(_TESTS_ROOT).as_posix()
    except ValueError:  # a path outside the tests tree (a unit-test probe)
        relative = path.name
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _is_skip_like(node.func, skip_names):
            # A skipif's condition is its first positional argument; for
            # `skip(msg)` every positional is a message. Strings are a
            # condition only in the former — and the KIND is the resolved one,
            # so an aliased `skipper = pytest.mark.skipif` still counts.
            first_is_condition = _skip_kind(node.func, skip_names) \
                in _SKIPIF_NAMES
            named = bool(node.args) and _mentions_platform(
                node.args[0], platform_names, strings=first_is_condition)
            named = named or any(
                _mentions_platform(arg, platform_names, strings=False)
                for arg in node.args[1:])
            # `skipif` takes its condition by NAME too — `skipif(condition=
            # "sys.platform == 'darwin'")` is the same string condition, while
            # `reason=` beside it is prose.
            named = named or any(
                _mentions_platform(kw.value, platform_names,
                                   strings=first_is_condition
                                   and kw.arg == "condition")
                for kw in node.keywords)
            if named or _under_platform_condition(node, parents,
                                                 platform_names):
                return [relative]
        elif isinstance(node, ast.Call) \
                and _call_name(node.func) in _PARAMETRIZE_NAMES \
                and _mentions_platform(node, platform_names):
            # `parametrize("x", [] if sys.platform != "darwin" else [1])` — an
            # empty parameter set SKIPS the test off that platform, and the
            # same trick works through `fixture(params=…)`.
            return [relative]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name.startswith("test") \
                and _under_platform_condition(node, parents, platform_names):
            return [relative]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and node.name in _COLLECT_EXCLUSION_HOOKS \
                and _mentions_platform(node, platform_names, strings=False):
            # `pytest_ignore_collect` / `pytest_collection_modifyitems` that
            # filters on the platform: the test is never collected.
            return [relative]
        elif isinstance(node, ast.Name) \
                and node.id.startswith("collect_ignore") \
                and _under_platform_condition(node, parents, platform_names):
            return [relative]
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            # The binding itself, for the spellings where the condition is the
            # VALUE rather than an enclosing statement —
            # `collect_ignore = ["x"] if sys.platform != "darwin" else []` puts
            # the platform condition beside the target, not above it.
            targets = node.targets if isinstance(node, ast.Assign) \
                else [node.target]
            value = getattr(node, "value", None)
            guarding = _under_platform_condition(node, parents, platform_names)
            if value is not None and any(
                    isinstance(t, ast.Name)
                    and t.id.startswith("collect_ignore")
                    for t in targets) \
                    and (guarding or _mentions_platform(value,
                                                        platform_names)):
                return [relative]
            # `pytestmark = pytest.mark.skip` — a whole-module skip with no
            # CALL to see, so only the binding gives it away. The mark can be
            # nested (`[pytest.mark.skip]`) or conditional in the VALUE
            # (`… if sys.platform != "darwin" else []`), so the whole subtree is
            # searched — the same shape `collect_ignore` already handles.
            if value is not None and any(
                    (isinstance(t, ast.Name) and t.id == "pytestmark")
                    or (isinstance(t, ast.Attribute)
                        and isinstance(t.value, ast.Name)
                        and t.value.id == "pytestmark")
                    for t in targets) \
                    and _has_skip_mark(value, skip_names) \
                    and (guarding or _mentions_platform(value,
                                                        platform_names)):
                return [relative]
        elif isinstance(node, ast.Expr) \
                and isinstance(node.value, ast.Call) \
                and isinstance(node.value.func, ast.Attribute) \
                and node.value.func.attr in ("append", "extend", "insert") \
                and isinstance(node.value.func.value, ast.Name) \
                and node.value.func.value.id == "pytestmark" \
                and _has_skip_mark(node.value, skip_names) \
                and _under_platform_condition(node, parents, platform_names):
            # `pytestmark.append(pytest.mark.skip)` under a platform condition
            return [relative]
    return []


def test_platform_gated_tests_are_registered():
    """Every platform-gated test file (in the shapes the scan reads) is
    enumerated, with what CI cannot verify.

    An unregistered gate is not a bug in the gate — it is a silent hole in the
    EVIDENCE: the job stays green and nothing distinguishes "verified" from
    "skipped on this platform" (#4162). Registering it does not make CI run it;
    it makes the gap findable by the next lane that reads a green carve-out leg.

    The entry is keyed by FILE, deliberately: the gate usually lives in a
    fixture or helper, so a per-test key would mean call-graph analysis, and a
    second gated test added to an already-registered file is covered by the
    entry that is already there.

    `conftest.py` is scanned alongside the tests, and keys are PATHS relative to
    the tests root: a fixture gate in a conftest is exactly the "gate lives in a
    fixture" case this is keyed for, and three conftest.py files plus two
    same-named test modules exist, so a bare filename collides.
    """
    found: set[str] = set()
    for path in sorted(_TESTS_ROOT.rglob("*.py")):
        if not (path.name.startswith("test_")
                or path.name == "conftest.py"):
            continue
        found.update(_platform_gates(path))

    registered = set(PLATFORM_GATED_TESTS)
    assert not (found - registered), (
        "these files carry a `sys.platform` skip that runs nowhere on this "
        "platform (CI is ubuntu-latest for every job) and are not registered "
        f"in PLATFORM_GATED_TESTS: {sorted(found - registered)} — add it with "
        "what CI therefore does NOT verify (#4162)")
    assert not (registered - found), (
        "PLATFORM_GATED_TESTS lists a file with no platform gate any more — "
        f"delete the entry (or the gate was spelled differently): "
        f"{sorted(registered - found)}")
    for name, reason in PLATFORM_GATED_TESTS.items():
        assert isinstance(reason, str) and len(reason) > 80, (
            f"{name}: the registry entry must say what CI cannot verify, not "
            f"just that a gate exists: {reason!r}")


# Every spelling a review cycle demonstrated that `_platform_gates` missed, and
# every look-alike that must stay unflagged. They live here, as a test, because
# eight cycles each narrowed the scan and each fix was verified by hand — a
# battery that runs nowhere is how the next narrowing ships. When this reds, the
# scanner lost a shape it once had.
_PLATFORM_GATE_SPELLINGS: tuple[tuple[str, bool], ...] = (
    ('import sys, pytest\n@pytest.mark.skipif(sys.platform != "darwin", reason="m")\ndef test_x(): pass\n', True),
    ('import sys, unittest\n@unittest.skipIf(sys.platform != "darwin", "m")\ndef test_x(self): pass\n', True),
    ('import sys, unittest\n@unittest.skipUnless(sys.platform == "darwin", "m")\ndef test_x(self): pass\n', True),
    ('import sys, unittest\ndef f():\n    if sys.platform != "darwin":\n        raise unittest.SkipTest("m")\n', True),
    ('import pytest\n@pytest.mark.skipif("sys.platform != \'darwin\'", reason="m")\ndef test_x(): pass\n', True),
    ('import sys, pytest\npytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="m")\n', True),
    ('import pytest\nsk = pytest.mark.skipif\n@sk("sys.platform != \'darwin\'")\ndef test_x(): pass\n', True),
    ('import sys, pytest\nIS_DARWIN = sys.platform == "darwin"\ndef f():\n    if not IS_DARWIN:\n        pytest.skip("m")\n', True),
    ('import pytest\nfrom sys import platform as plat\ndef f():\n    if plat != "darwin":\n        pytest.skip("m")\n', True),
    ('import sys as s, pytest\ndef f():\n    if s.platform != "darwin":\n        pytest.skip("m")\n', True),
    ('import platform as p, pytest\ndef f():\n    if p.system() != "Darwin":\n        pytest.skip("m")\n', True),
    ('import sys, pytest\ndef f():\n    if sys.platform != "darwin":\n        pytest.importorskip("maconly")\n', True),
    ('import sys, pytest\ndef f():\n    match sys.platform:\n        case _:\n            pytest.skip("m")\n', True),
    ('import sys, pytest\ndef f():\n    sys.platform == "darwin" or pytest.skip("m")\n', True),
    ('import sys, pytest\ndef f():\n    pytest.skip("m") if sys.platform != "darwin" else None\n', True),
    ('import sys, pytest\nskipper = pytest.skip\ndef f():\n    if sys.platform != "darwin":\n        skipper("m")\n', True),
    ('import sys, pytest\ndef f():\n    if sys.platform != "darwin":\n        getattr(pytest, "skip")("m")\n', True),
    ('import sys, pytest\n@pytest.fixture(autouse=True)\ndef _f():\n    if sys.platform != "darwin":\n        pytest.skip("m")\n', True),
    ('import sys\ndef f():\n    if sys.platform == "darwin":\n        def test_x():\n            pass\n', True),
    ('import sys\ncollect_ignore = []\nif sys.platform != "darwin":\n    collect_ignore.append("t.py")\n', True),
    ('import sys\ncollect_ignore = ["t.py"] if sys.platform != "darwin" else []\n', True),
    ('import sys\ndef pytest_ignore_collect(collection_path, config):\n    if sys.platform != "darwin":\n        return True\n', True),
    ('import sys, pytest\nif sys.platform != "darwin":\n    pytestmark = pytest.mark.skip\n', True),
    ('import sys, pytest\npytestmark = pytest.mark.skip if sys.platform != "darwin" else []\n', True),
    ('import sys, pytest\npytestmark = [pytest.mark.skip] if sys.platform != "darwin" else []\n', True),
    ('import sys, pytest\n@pytest.mark.skipif(condition="sys.platform != \'darwin\'", reason="m")\ndef test_x(): pass\n', True),
    ('import sys, pytest\n@pytest.mark.parametrize("x", [] if sys.platform != "darwin" else [1])\ndef test_x(x): pass\n', True),
    ('import sys, pytest\n@pytest.fixture(params=[] if sys.platform != "darwin" else [1])\ndef f(request): pass\n', True),
    ('import sys, functools, pytest\nmacos_only = functools.partial(pytest.mark.skipif, reason="macOS")\n@macos_only(sys.platform != "darwin")\ndef test_x(): pass\n', True),
    ('import sys, functools, pytest\nskip_mac = functools.partial(pytest.skip, "needs macOS")\ndef f():\n    if sys.platform != "darwin":\n        skip_mac()\n', True),
    ('import sys, pytest\ndef f():\n    if getattr(sys, "platform") != "darwin":\n        pytest.skip("m")\n', True),
    ('import sys, pytest\nif sys.platform != "darwin":\n    pytestmark.append(pytest.mark.skip)\n', True),
    # Look-alikes: prose, plain non-platform gates, and unreadable source.
    ('import pytest\n@pytest.mark.skipif(True, reason="runs on every platform.")\ndef test_x(): pass\n', False),
    ('import pytest\npytestmark = pytest.mark.skip\n', False),
    ('import pytest\npytestmark = pytest.mark.skipif(True, reason="slow")\n', False),
    ('import pytest\n@pytest.mark.parametrize("x", [1, 2])\ndef test_x(x): pass\n', False),
    ('import functools, pytest\nonly_slow = functools.partial(pytest.mark.skipif, reason="slow")\n@only_slow(True)\ndef test_x(): pass\n', False),
    ('import pytest\n@pytest.mark.skipif(condition=True, reason="slow")\ndef test_x(): pass\n', False),
    ('import pytest\ndef f():\n    pytest.skip("not supported on this platform.")\n', False),
    ('import pytest\ndef f():\n    if 1 == 1:\n        pytest.skip("no")\n', False),
    ('import unittest\n@unittest.skip("no")\ndef test_x(self): pass\n', False),
    ('import slow\ncollect_ignore = ["t.py"] if slow.flag else []\n', False),
    ('collect_ignore = ["test_slow.py"]\n', False),
    ('def pytest_ignore_collect(collection_path, config):\n    return True\n', False),
    ('def broken(:\n', False),
)


def test_platform_gate_scan_covers_the_known_spellings(tmp_path):
    """Each spelling a review found, in the scanner's own regression net."""
    probe = tmp_path / "test_probe.py"
    missed, overreach = [], []
    for source, gated in _PLATFORM_GATE_SPELLINGS:
        probe.write_text(source)
        if bool(_platform_gates(probe)) != gated:
            (missed if gated else overreach).append(source)
    assert not missed, (
        "these platform gates are no longer detected, so the file would run "
        f"nowhere in CI unregistered: {missed}")
    assert not overreach, (
        f"these are not platform gates but are now flagged: {overreach}")


def test_every_gated_spelling_carries_the_scan_prefilter_token():
    """The prefilter's precondition, pinned (#9017).

    Non-vacuity: `test_platform_gate_scan_covers_the_known_spellings` already
    runs `_platform_gates` over every spelling, so a prefilter that stopped
    matching this token reds THERE (the scan would return no gates). This test
    pins the precondition itself — that no spelling is gate-detected without
    carrying `_PLATFORM_GATE_TOKEN` — so the two cannot drift apart.

    `_platform_gates` skips any file whose bytes lack `_PLATFORM_GATE_TOKEN`
    WITHOUT parsing it — 1,009 of the scan's 1,068 files (94% of the FILES; 83%
    of the run time, because the 59 that survive include the big ones). The
    filter is only sound while every detectable gate names the platform, so a
    new spelling that reached the scan some other way (a dynamic getattr, a
    marker name that never mentions the platform) would be filtered out
    silently, which is exactly the false green the scan exists to prevent.

    A gate's condition must come from `sys.platform`, `import platform`,
    `from sys import platform`, or a string naming it — every one of those
    sources spells the token. This test states that as an assertion instead of
    leaving it to a comment: a spelling that breaks the property reds HERE,
    next to the spelling, rather than disappearing from CI.
    """
    token = _PLATFORM_GATE_TOKEN.decode()
    missing = [src for src, gated in _PLATFORM_GATE_SPELLINGS
               if gated and token not in src]
    assert not missing, (
        "these spellings are platform gates the prefilter would never parse, "
        f"so they can no longer be detected at all: {missing}")


# Every shape `_module_level_embedded_only` is written to recognise, in the
# direction each one must go. THREE rows never spell `embedded_only` and would be
# silently dropped by a prefilter on the MARKER NAME: the value is bound by an
# import, by an import under an alias, or by a call/`getattr` whose name is built
# by concatenation — and the detector returns True for exactly those,
# deliberately ("unknowable here, so unknowable counts as marked"). That is why
# the source scan prefilters on `pytestmark`.
_EMBEDDED_MARK_SPELLINGS: tuple[tuple[str, bool], ...] = (
    ("import pytest\npytestmark = pytest.mark.embedded_only\n", True),
    ("from _marks import pytestmark\n", True),
    ("from x import pytestmark as pytestmark\n", True),
    ("globals().update(pytestmark=pytest.mark.embedded_only)\n", True),
    ("import pytest\nmark = pytest.mark.embedded_only\npytestmark = mark\n", True),
    ("import pytest\nP = 'embedded'\npytestmark = getattr(pytest.mark, P + '_only')\n", True),
    ("import pytest\npytestmark = [pytest.mark.embedded_only] if X else []\n", True),
    ("import pytest\npytestmark = pytest.mark.slow\n", False),
    ("import pytest\ndef test_x(): pass\n", False),
)


def test_module_scope_embedded_only_scan_covers_the_known_spellings():
    """The detector's battery — the mirror of `_PLATFORM_GATE_SPELLINGS`.

    The counter-part pin for `test_platform_gate_scan_covers_the_known_spellings`:
    the source scan in `test_module_level_embedded_only_modules_are_carve_out`
    now skips files that cannot bind `pytestmark`, so the shapes that must stay
    DETECTABLE need a battery of their own. Without it, narrowing the detector
    (or the prefilter) is invisible until a module is skipped green.
    """
    missed, overreach = [], []
    for source, marked in _EMBEDDED_MARK_SPELLINGS:
        if _module_level_embedded_only(ast.parse(source)) != marked:
            (missed if marked else overreach).append(source)
    assert not missed, (
        "these module-level embedded_only bindings are no longer detected, so "
        f"the module would be collected and skipped green: {missed}")
    assert not overreach, (
        f"these are not module-level embedded_only bindings but red: {overreach}")


def test_the_embedded_source_scan_REPORTS_every_known_spelling(tmp_path):
    """The source scan, END TO END, over every shape it must catch (#9017).

    Deliberately runs `_modules_with_module_level_embedded_only` — token filter,
    read, parse and detector — against a real directory, instead of asserting a
    token string against the battery. The first cut of this test did the latter,
    and review cycle 2 killed it by mutation: reverting the filter to
    `b"embedded_only"` (which skips the import / call-bound shapes the detector
    reds on) left EVERY test green, because the assertion only ever compared the
    battery to a literal. This one reds, because the import shape never reaches
    the detector at all.
    """
    expected = set()
    for i, (source, marked) in enumerate(_EMBEDDED_MARK_SPELLINGS):
        name = f"test_probe_{i}_x.py"
        (tmp_path / name).write_text(source)
        if marked:
            expected.add(name)
    # A file whose name pytest would not collect must be ignored even when it
    # carries the marker: the scan's universe is the collection, not the tree.
    (tmp_path / "helper.py").write_text("import pytest\npytestmark = pytest.mark.embedded_only\n")
    reported = {Path(o).name
                for o in _modules_with_module_level_embedded_only(set(), root=tmp_path)}
    assert reported == expected, (
        "the source scan's token pre-filter changed what it can SEE — these "
        f"missed: {sorted(expected - reported)}, unexpected: {sorted(reported - expected)}")
