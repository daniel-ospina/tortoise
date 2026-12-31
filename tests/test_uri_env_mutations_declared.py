# tests/test_uri_env_mutations_declared.py
"""Epic #1647 Task 7 Step 5: TORTOISE_DB_URI env-mutation routing guard.

Every delenv/setenv/os.environ mutation of TORTOISE_DB_URI in a NON-allowlist
(migrated) test file must be DECLARED in DELIBERATE_URI_MUTATIONS with its
lane intent. An undeclared mutation reds: a docker-half test that silently
delenvs the URI constructs embedded and passes green — O1/T1's "≥90% on
docker" math then counts it as docker-covered while it never touches the
server (the #942 vacuity vector, cycle-8 P1-3).

SCOPE (#9061): every test module in the tree, at any depth —
`tests/**/test_*.py` (1076 modules as of 2026-10-18), and the carve-out
exemption applies to the MODULE its stem resolves to — `tests/<stem>.py`, or the
registry's subdirectory module where that is where it lives
(`test_smoke_embedded` → `tests/bench/`), never to a same-named file elsewhere.
It used to be
`tests/test_*.py` plus `tests/e2e/test_*.py`, which left
`tests/longmem_eval/`, `tests/e2e/auth/`, `tests/e2e/hosted/`, `tests/eval/…`,
`tests/bench/` and `tests/mini_beir/` outside a guard whose whole purpose is
to notice a mutation wherever it is written: 72 modules and 7 live mutation
sites were unscanned while it reported green. `test_both_guards_scan_the_
recursive_population` binds the two GUARDS to that enumeration (a pin on the
helper alone stayed green when both guards were reverted to the flat glob),
and `test_a_subdirectory_module_cannot_inherit_a_carve_out_exemption` keeps
the exemption from following a stem into a subdirectory.

Lane intents:
  DELIBERATE_URI            — the site intentionally forces the docker lane
                              (module-level live probes, docker-lane fixture
                              setenv, E2E lane controls, deliberately-
                              unreachable URI probes).
  DELIBERATE_EMBEDDED_LANE  — the site intentionally forces the embedded lane
                              (a VISIBLE lane switch — the test's env control
                              IS the point: embedded-SDK constructions, the
                              relative-path reject probe, localhost-candidates
                              probe).

Carve-out files (TEST_NO_REDIRECT_STEMS, Task 5) are EXEMPT — their
mutations cannot flip a lane (no redirect fires for them by design). The
epic's OWN env-control seam unit surfaces (test_redirect_seam,
test_wipe_server, test_round_trip_parity, test_loopback_predicate_single_source)
are exempt too — env control IS the test input there. ep_e2e_patterns.py and
ep_diagnostic.py are helper scripts (not test_-prefixed modules) with
module-level URI sets — outside the pytest scan set.

## Restoration guard (#2084) — the #2062 pop-without-restore class

The declaration check above validates DECLARATION only. The #2062 incident
(2026-09-01): test_index_restore.py + test_index_cli.py module-scoped autouse
fixtures popped TORTOISE_DB_URI at setup AND teardown — never restoring.
The guard stayed green (the pops WERE declared) but every docker-lane test
AFTER them in the same pytest process constructed embedded SDKs on the
shared default path (15 deterministic CI failures). PR #2073 fixed the two
instances (MonkeyPatch + mp.undo) but the guard itself could not catch the
CLASS. This file's second guard additionally requires that every RAW
(non-monkeypatch) TORTOISE_DB_URI mutation at MODULE scope or inside a
FIXTURE body is paired with a restoration mechanism:

  * pytest.MonkeyPatch() … mp.undo() — auto-undo (the #2073 fixed pattern);
    monkeypatch fixture-param calls (monkeypatch.delenv/setenv) are equally
    safe — pytest auto-undoes at teardown (function-scoped monkeypatch is
    restored before the next test, and a module-scoped fixture cannot even
    take the function-scoped monkeypatch param — ScopeMismatch). NOTE: the
    bare-instance call forms (mp.delenv/mp.setenv) are intentionally NOT in
    the declaration census regex (_MUTATION_RE) — the restoration guard's
    undo requirement is their coverage (pinned in
    test_declaration_regex_census_surface).
  * save-restore: `_old_uri = os.environ.get("TORTOISE_DB_URI")` captured
    (fixture body or module top) and assigned BACK (in a finally / after
    yield) — the module-level live-probe pattern.
  * carve-out exemption: carve-out stems are embedded-only by design — no
    redirect fires for them, so their URI pops are no-ops w.r.t.
    lane-flipping. They run in the URI-less carve-out lane
    (TORTOISE_TEST_CARVE_OUT=1) and never co-run with docker-lane files in
    the same pytest process, so a leaked pop cannot poison docker-lane
    tests. **Exemption decision (#2084):** the comparison is normalized to
    TEST-MODULE STEMS (``f.name[:-3]``) so the documented
    TEST_NO_REDIRECT_STEMS carve-out actually fires — the stem list is
    the canonical carve-out registry (shared with test_markers.py /
    test_derived_names.py, which use the same exempt-set shape). This is
    deliberate and DOCUMENTED — it is NOT a blanket license for
    module-scoped pops in docker-lane (allowlisted) files, which the
    fixture/scope check above catches (a pop in test_index_restore.py /
    test_export_cli.py etc. still reds).

Static heuristic, by design (the guard is a regex-based census today): a
file with a fixture-scope raw mutation must show an in-body restore of a
captured URI var; a top-level raw mutation must show a file-level
save-restore. This is not dataflow analysis — it catches the pop-without-
restore CLASS, not every leak.

## Empty-means-unset READ census (#3094) — the #2589/#2930 trap

The third arm fails closed on a `TORTOISE_DB_URI` READ that carries a default
a set-but-empty variable defeats, unless the site carries a reasoned inline
exemption. See the `#3094` section below for the contract, the scope boundary
and the `empty-uri-default-ok:` marker.
"""
from __future__ import annotations

import ast
import io
import re
import sys
import tokenize
import warnings
from pathlib import Path

_TESTS_ROOT = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_ROOT.parent


def _iter_test_module_paths() -> list[Path]:
    """Every test module in the tree, at ANY depth (#9061).

    A non-recursive `glob("test_*.py")` plus `e2e/` reached 1004 of the 1076
    test modules and stated no boundary, so `tests/longmem_eval/`,
    `tests/e2e/auth/`, `tests/e2e/hosted/`, `tests/eval/…`, `tests/bench/` were
    all silently outside a guard whose whole purpose is to notice a mutation
    wherever it is written. It also made the census's guarantee depend on a
    filename's directory, which nothing enforces.

    Recursive by construction, and `test_the_scan_is_recursive` pins that so a
    later "simplify" cannot quietly restore the blind spot.
    """
    return sorted(_TESTS_ROOT.glob("**/test_*.py"))


def _scan_key(path: Path) -> str:
    """The declaration key for *path*: `tests/`-relative, so a subdirectory
    file cannot share a declaration with a same-named top-level one."""
    return path.relative_to(_TESTS_ROOT).as_posix()

# ── DELIBERATE_URI_MUTATIONS (cycle-8 P1-3) ─────────────────────────────────
# dict[file, list[regex]] — every mutation line in `file` must match at least
# one declared regex. The regexes are site-CLASS patterns (robust to line
# drift); the lane intent is documented per entry.
DELIBERATE_URI_MUTATIONS: dict[str, list[str]] = {
    # DELIBERATE_EMBEDDED_LANE (#17873): the continuity subprocess reads the
    # same temporary embedded store that the test seeds.
    "test_injection_ax_gate.py": [
        r'^monkeypatch\.delenv\("TORTOISE_DB_URI", raising=False\)$',
    ],

    # #15138: the census's open seam is driven through a FAKE projection
    # (`monkeypatch.setattr("tortoise.projection.FalkorProjection", _FakeProjection)`),
    # so the URI is NEVER dialled — it is the INPUT that selects `from_uri` over the
    # path arm, and the test asserts which kwargs the seam passes (`via="uri"` vs
    # `via="path"`). DELIBERATE_URI intent: the fake IS the subject, so a real URI
    # would defeat the assertion rather than exercise anything; `monkeypatch`-scoped,
    # so no lane state leaks.
    # Doctor also clears the ambient URI so its offline bare-graph check
    # exercises the explicit --db input and fails if it attempts a probe.
    "test_15138_graph_topology.py": [
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*"redis://localhost:6379/0"',
        r'^monkeypatch\.delenv\("TORTOISE_DB_URI", raising=False\)$',
    ],

    # #14919: the two TestClient FIXTURES force the embedded lane — the delenv IS the
    # fixture, not a workaround. ⚠️ CORRECTED (#15164 review round 1, P2): an earlier
    # spelling of this entry credited the sites to "two cases assert the route refuses
    # WITHOUT a database (`503` no-container, and the credential-scope refusal)" — that
    # describes cases this file does not contain (`grep -c 503
    # tests/test_14919_rest_ingest.py` is 0, and no case uses a scoped credential). The
    # real subject is these two fixtures, `sb` (`:109`) and `reg` (`:136`): `sb` builds a
    # fake control plane over a TEMP embedded graph and `reg` exercises the registry
    # lane, and neither may resolve an ambient URI — a redirect would fold either run
    # onto the shared server graph and the tenant-binding assertions would grade
    # somebody else's data. `monkeypatch`-scoped, so no lane state leaks.
    "test_14919_rest_ingest.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"',
    ],

    # #16154: the authenticated HTTP/MCP/REST shortcut test forces the embedded
    # lane because it exercises the registry/API-key auth path over a throwaway
    # store at `TORTOISE_DB_PATH` (`tmp_path`-bound): an ambient URI would fold
    # that store onto the shared server graph and the 401/403 and whole-reply
    # parity assertions would grade somebody else's data. The delenv IS the
    # lane switch; `monkeypatch`-scoped, so no lane state leaks.
    "test_16154_empty_issue_lookup.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"',
    ],

    # #15546: the fault-in file's END-TO-END pair (`test_an_armed_leg_stood_down_...`,
    # `test_a_query_less_full_scan_...`) needs a REAL read, so its `sdk` fixture
    # builds an embedded store at `TORTOISE_DB_PATH`: an ambient URI would fold
    # that throwaway store onto the shared server graph, and the two assertions
    # (a stand-down entry's presence, and its absence on a structural-only scan)
    # would grade whatever else that graph held. DELIBERATE_EMBEDDED_LANE
    # intent, `monkeypatch`-scoped, so no lane state leaks. The file's OTHER
    # tests stay hermetic (stub graph handle, injected searcher) — and no count is
    # stated, because the number is the thing that rots (the test module's own
    # header states no count either).
    "test_13103_fault_in.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"',
    ],

    # #17654: cold_sdk needs the DELIBERATE_EMBEDDED_LANE for real BM25
    # over an isolated store. An ambient Docker URI redirects that store.
    "test_17654_record_lexical_cold_search.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI", raising=False\)',
    ],

    # #13989: the eviction-arming measurement's two shim cases build a service with
    # NO database reachable so the arming decision is isolated from lane state —
    # an ambient URI would let the shard resolve a server graph and the arming
    # assertion would grade whatever the shared lane held. DELIBERATE_EMBEDDED_LANE
    # intent, `monkeypatch`-scoped. Declared here because the file landed without
    # the declaration and this guard redded on `main` once the file was censused.
    "test_13989_eviction_arming.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"',
    ],
    # #13990: the throwaway-store guard cases assert that the capstone harness
    # IGNORES an ambient TORTOISE_DB_URI (only the explicit TORTOISE_CAPSTONE_*
    # pair is admitted). The hostile ambient value IS the subject, so a real URI
    # would defeat the assertion rather than exercise anything; `monkeypatch`-
    # scoped, and the value never dialled.
    "test_13990_storage_capstone.py": [
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"',
    ],
    # #14318: the session-delete record-turn file's `hosted` fixture builds its
    # TestClient and SDK over a TEMP embedded store at `TORTOISE_DB_PATH`
    # (`_ha._make_sdk(namespace=ORG_ID)` resolves the ambient env): an ambient
    # docker URI would divert the graph onto the shared server and the
    # turn-erasure assertions would grade somebody else's data. The delenv IS
    # the LANE SWITCH (DELIBERATE_EMBEDDED_LANE), `monkeypatch`-scoped so no
    # lane state leaks.
    "test_10297_deleted_session_record_turns.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI",\s*raising=False\)',
    ],
    # #14318: the MCP/REST write-isolation file's two fixtures force the
    # EMBEDDED lane by blanking `TORTOISE_DB_URI` ("" is the repo's documented
    # empty-means-unset spelling) alongside a TEMP `TORTOISE_DB_PATH`. Both
    # suites stub only the graph SDK/record seam and assert over that throwaway
    # store; an ambient docker URI would divert them onto the shared graph and
    # defeat the write-isolation assertions. DELIBERATE_EMBEDDED_LANE intent,
    # `monkeypatch`-scoped so no lane state leaks.
    "test_16804_p0_mcp_write_isolation.py": [
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*""\)',
    ],
    # #12855: the stored-rows rewrite drives `main` against a TEMP embedded DB and
    # a TEMP journal — a URI redirect would fold the run onto the shared server
    # graph and the tool would rewrite somebody else's data. The delenv IS the
    # fixture (the tool refuses a journal-less target, so the target must be the
    # local one); every site uses `monkeypatch`, so no lane state leaks.
    "test_12855_outdated_rewrite.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"',
    ],

    # #8694: the MCP leg of the revocation-cascade file drives a REAL SDK registry
    # on a temp embedded DB (`TORTOISE_DB_PATH`) and must strip an ambient URI so
    # the SDK takes the embedded lane rather than resolving a server graph — a
    # redirect would let the mint/revoke assertions write to whichever graph
    # `TORTOISE_DB_URI` names. DELIBERATE_EMBEDDED_LANE intent, `monkeypatch`-scoped
    # so no lane state leaks.
    "test_key_revocation_cascade_8694.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"',
    ],
    # #12186: the capstone-measurement file is declared HERMETIC (no DB, no graph,
    # no docker, no network, no model call) in `config/ci-surfaces.yml`, and its
    # three sites exist to pin WHICH `run()` arm answers — not to reach a database.
    #   (1) `delenv` (door test): `run()` has four `return 3` arms and the door arm
    #       is the first. Pinning the environment EMPTY is what makes the URI arm
    #       LIVE (`_uri_refusal("")` refuses), so the test's reason assertion can
    #       tell the two adjacent arms apart — measured with the door guard
    #       neutralised: `1 failed`, the assertion reporting that the refusal that
    #       fired was NOT the door arm's (it quotes the URI arm's `REFUSED: no live
    #       FalkorDB in TORTOISE_DB_URI …`). With an accepted ambient URI instead the
    #       URI arm cannot answer at all (`_uri_refusal` returns None for
    #       docker/redis/rediss), so a deleted door guard reaches
    #       `FalkorProjection.from_uri` instead of refusing — a connection-layer error
    #       where the host is unreachable, and a full measurement against the LIVE
    #       server where it is up — which is precisely what pinning the environment
    #       empty prevents.
    #   (2) `setenv rediss://`: proves execution reaches `FalkorProjection.from_uri`
    #       at all — the assertion is the raised sentinel, not a message.
    #   (3) `setenv postgres://`: pins `run()`'s half of the URI guard. `_uri_refusal`
    #       is already pinned in BOTH directions at the unit level
    #       (`test_the_uri_guard_accepts_every_scheme_the_product_itself_supports`),
    #       so the predicate is not this row's DISTINCT cover — and gutting it
    #       (`_uri_refusal` -> `return None`) reds those pins AND this row (`2 failed`,
    #       because the run then dies on `from_uri`'s `ValueError` instead of refusing).
    #       What nothing else covers is that `run()` READS it and returns 3: with that
    #       block deleted the unit pins stay green and this row is the only red
    #       (`1 failed, 2 passed` over the uri-selected cases). With the block present
    #       the same input produces the instrument's own `rc=3` + "no live FalkorDB"
    #       refusal instead of an uncaught traceback. ⚠️ It does NOT prevent figures
    #       being written against an unusable backend — `FalkorProjection.from_uri`
    #       refuses the same scheme set and raises `ValueError` (measured:
    #       `resolve_db_endpoint` raises for `postgres://host/db` and for `""`), so the
    #       run dies either way; the row buys the actionable refusal, not the block.
    # Every site uses `monkeypatch`, so no lane state leaks. What keeps each off a
    # real store is per-site, not a shared "ports are stubbed" property: all three
    # stub `_user_door_binding`; the door test returns at the door arm, the
    # `rediss://` one stubs `FalkorProjection` and stops at its sentinel, and the
    # `postgres://` one constructs nothing because the URI guard returns 3 BEFORE
    # `from_uri` is called.
    # ⛔ ONE ARM PER STRIPPED LINE, `^`…`$`-anchored to THIS row's three spellings:
    # `_is_declared` matches each censused line on its own, so these three spellings are
    # all the row authorizes and any FUTURE site in the same file reds until it is
    # triaged (#11083 — a looser, unanchored arm would ride along silently, which is
    # exactly the #942 vacuity vector this census exists to catch). ⚠️ This is a
    # deliberate narrowing of THIS row, not a description of the table: the dict
    # header's norm is site-CLASS patterns "robust to line drift", most rows (and the
    # row above) are unanchored, and only a handful are anchored — so do not read this
    # row as evidence that another row already reds on a new spelling; check that row.
    "test_capstone_12186_recall.py": [
        r'^monkeypatch\.delenv\("TORTOISE_DB_URI", raising=False\)$',
        r'^monkeypatch\.setenv\("TORTOISE_DB_URI", "rediss://:pw@falkordb\.example:6379/g"\)$',
        r'^monkeypatch\.setenv\("TORTOISE_DB_URI", "postgres://host/db"\)$',
    ],
    # ── DELIBERATE_EMBEDDED_LANE: SDK-level tests force the embedded lane so
    #    the constructions never ride the URI (the delenv IS the point) ──────
    # #2944: the two embedded allow-path tests force the embedded lane so the
    # REAL wipe+replay runs against a temp DB file — a URI redirect would
    # fold the assertion onto a shared server graph. The delenv IS the point;
    # the fixture-param monkeypatch auto-restores (no lane leak).
    "test_destructive_wipe_guard.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #12943 the cache leg: the SHAPE UNDER TEST is a deployment with the record
    # armed and NO shared cache (`TORTOISE_RECORD_DSN` set, `TORTOISE_DB_URI`
    # empty) — the shape measured at 2 objects / 3 points in Postgres and 0 / 0
    # in FalkorDB. The delenv IS the fixture: under `TORTOISE_TEST_MODE=1` the
    # docker-lane redirect rewrites an explicit-path construction onto the
    # ambient server, and `cache_leg` deliberately exempts that (correctly — a
    # redirected cache IS shared), so without the delenv the split-shape tests
    # would silently assert against the coherent lane and pass for the wrong
    # reason. The convergence legs keep the ambient URI on purpose: they compare
    # the two stores against it.
    "test_12943_cache_leg.py": [
        # the split-shape fixture: a deployment with NO shared cache
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"',
        # the redirect-exemption arm (DELIBERATE_URI): it forces the shared lane
        # to prove the exemption does not over-count
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"',
    ],
    # #12949: main() writes TORTOISE_DB_URI directly from `--db
    # docker://:x@localhost:1/g`; this line seeds monkeypatch so pytest's undo
    # restores the ambient value (absent stays absent). The SDK is faked, no dial.
    "test_12949_reconcile_defaults.py": [
        r'^monkeypatch\.setenv\("TORTOISE_DB_URI",\s*os\.environ\.get\("TORTOISE_DB_URI"\)\s*or\s*""\)$',
    ],
    # #9664 capstone connector (the ChatGPT onboarding journey): the test drives
    # the REAL HTTP app + tenancy resolver + record seam against a local SQLite
    # db (`TORTOISE_DB_PATH` to a tmp_path), so it forces the EMBEDDED lane — the
    # delenv IS the point, and a URI redirect would fold the assertion onto a
    # shared server graph. Declared here because the module landed without its
    # entry, which reds this gate on `main` (measured 2026-10-24: the only
    # undeclared mutation in the tree).
    "test_9664_capstone_connector_to_record.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #13036 row V2 (PR #13886) capstone payload contract — the same shape and the
    # same reason as #9664 above, which this row deliberately mirrors: the `seeded`
    # fixture drives the REAL HTTP app (`create_http_app`) + tenancy resolver +
    # `POST /mcp` transport against a local embedded store (`TORTOISE_DB_PATH` to a
    # `tmp_path`), so the URI is UNSET on purpose — an ambient-URI redirect would
    # point `_get_org_sdk` at a shared server graph and the seeded claim, operator
    # and decision chain this suite asserts out of every payload would not be there,
    # i.e. it would fail for a reason unrelated to the code under test. The `delenv`
    # IS the measurement (DELIBERATE_EMBEDDED_LANE), exactly as in the module above.
    "test_13036_capstone_v2.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # ⛔ #13886 merge: `test_13557_13558_reachable_reads.py` had FOUR rows for this one
    # file in this dict after the merge — this one, `main`'s #13903 copy at the head of
    # the dict, one more at the tail, plus the branch's own. Python keeps the LAST
    # silently, so three of them would have authorized nothing while reading as
    # coverage. ONE row survives (the #13903 copy at the tail of this dict, which pins
    # the `_uri()` value AND anchors the whole stripped line); the other three were
    # dropped, per this gate's own rule. See that row's note.
    # #12521: `test_10015_organisation_account.py` landed URI-unsets with no
    # register row (`monkeypatch.delenv("TORTOISE_DB_URI", raising=False)`, at `:49`
    # and `:257`), which reds this gate on `main` — the same "module landed without
    # its entry" shape as #9664 above and #12275 below. Both are the embedded-lane
    # control, and they point the resolver in OPPOSITE ways, so one sentence does not
    # describe both:
    #   the `sdk` fixture — unsets the ambient URI and points `TORTOISE_DB_PATH` at a
    #     tmp DB, then opens the handle on the SAME store, because `resolve_org_limits`
    #     resolves the registry through `quota._make_sdk(namespace="registry")` and the
    #     ambient env, never the caller's handle. A URI redirect THERE would make the
    #     resolver read an ambient server, so the account row would be missing for a
    #     reason unrelated to the code under test.
    #   `test_an_account_the_gates_cannot_see_is_refused_not_reported_absent` — the
    #     deliberate MISMATCH case, and it takes no `sdk` fixture: it unsets the URI in
    #     the test body and points the resolver at a DIFFERENT local store than its own
    #     handle, so TWO control planes ARE the thing under test. ⛔ A shared-server
    #     graph still RAISES the same `ControlPlaneError` here — `_make_sdk` takes the
    #     URI branch, the server holds no such Team row, and this handle's own registry
    #     does — so the redirect does NOT change the assertion. Its cost is that the
    #     second plane stops being the store this test NAMES, and on a box with no live
    #     server the resolver fails before the assertion is reached at all.
    # The `delenv` IS the point at both, and the monkeypatch is fixture/function-scoped
    # and auto-restored, so no lane flip can leak into a later module.
    "test_10015_organisation_account.py": [
        # Pinned to the literal those sites spell (`raising=False` at `:49` and at
        # `:257`) rather than to a bare `delenv("TORTOISE_DB_URI"` arm, so a FUTURE
        # bare delenv in this file is not authorized.
        # `raising=False` is the DOMINANT spelling across `tests/` — an order of
        # magnitude more common than the key-only form — so a future site repeating
        # this exact literal is SILENCED by this arm and must be triaged BY HAND. No
        # TREE-WIDE numeral is quoted on purpose: the count moves with every commit
        # that touches `tests/`, and a cardinal nobody can state twice is how "Two
        # sites" went stale here. The narrowing still earns its place, and no other
        # arm in this table does it: every other `delenv` arm here stops at the
        # variable name. The one thing it DOES guarantee is asserted, not merely
        # claimed — `test_declaration_path_rejects_undeclared` reds if the arm is
        # widened.
        # ⛔ The in-flight #12601 carries BOTH of this file's rows — this one AND the
        # `test_published_artifact_canary.py` row above — with IDENTICAL arms. A
        # second identical row is a duplicate dict key: `ruff` reds it `F601` in the
        # lint leg, and `test_dod_5090_probe.py`'s duplicate-key scan (see this
        # file's own note on it further down) reds it in the pytest shard. Neither removes the hazard —
        # the later key still shadows the earlier — so whichever of the two PRs lands
        # second must drop the duplicate row in EACH of the two pairs, not add a
        # third: clearing only the `test_10015…` one leaves the duplicate
        # `test_published_artifact_canary.py` key this PR exists to clear.
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI",\s*raising=False'],
    # #13833 (the #13557/#13558 read-path rewrite, commit `1231060fd2`) landed
    # `test_13557_13558_reachable_reads.py` with one URI mutation and no row here,
    # which reds THIS gate on `main` — the same "module landed without its entry"
    # shape as #9664 / #12275 / #12521 above (measured: at `main` `e3f894b31b` the
    # only undeclared site in the tree is the one named below, and it reproduces in
    # a pristine detached worktree, so this is the tree, not a box).
    #
    # The site is the module's `sdk` fixture: `monkeypatch.setenv("TORTOISE_DB_URI",
    # _uri())`. It is DELIBERATE_URI, NOT an embedded-lane escape, and the reason is
    # the VALUE: `_uri()` RESOLVES a URI the module's own import-time probe already
    # PROVED — ambient `TORTOISE_DB_URI`, else `_WORKING_URI` (the candidate the
    # `_probe` ladder accepted), else `_live_utils.docker_uri("tortoise_test_13557",
    # password=None)`. So the setenv RE-PINS a reachable store; it cannot fold a
    # docker-half test onto embedded, which is the #942 vacuity vector this census
    # exists for. (Precisely: `_uri()`'s own ladder is NOT byte-identical to the
    # probe's — the probe tries env → `docker_uri` → `legacy_uri`, while `_uri()`
    # tries env → `_WORKING_URI` → `docker_uri(password=None)` — so the claim is not
    # "the same ladder", it is "the probe's answer is reused".) That reuse is the
    # point: the probe decides `@_docker_only`, and if a test were admitted on one URI
    # and opened a handle on another, every live-store assertion here would run
    # against a store the probe never proved.
    # Coverage of the live-store reads is the 15 `@_docker_only`-marked tests. The one
    # other test that takes the `sdk` fixture,
    # `test_the_ended_scope_still_refuses_an_explicit_query`, is NOT marked — it asserts
    # a `ValueError` raised BEFORE any query, so it needs no store and cannot pass
    # vacuously embedded (do not restate that as "every `sdk` test skips"; 16 take the
    # fixture, 15 are marked). The remaining 10 tests take no `sdk` at all.
    #
    # No leak: the mutation lives in a function-scoped `monkeypatch` FIXTURE, so it is
    # auto-undone at teardown. ⛔ Do not read the restoration guard as covering it —
    # that guard reds on RAW module-scope/fixture-body mutations only, so this row's
    # safety is the `monkeypatch` param, exactly as the other fixture rows here.
    #
    # The arm pins the VALUE (`_uri()`), not just the variable name, so a FUTURE site
    # in this file with a different expression is NOT authorized and must be triaged
    # by hand (the #11083 hazard: an arm wider than the site it was written for
    # authorizes sites nobody reviewed). Reformatting the call is likewise a re-triage,
    # not a silent pass.
    # ⚠️ The ROW for this file is NOT here: this block is the #13886 merge's record of a
    # dropped duplicate. The single surviving row is at the tail of this dict, fully
    # anchored to the stripped line (`^monkeypatch\.setenv("TORTOISE_DB_URI", _uri\(\)\)$`).
    # ⛔ #12631 (the root this block records): THREE rows for this key had already landed
    # inside ~4 minutes BEFORE that merge — #13929's, then #13926's, then #13928's squash
    # (147 rows / 145 unique keys at `f2e5e3a98f`) — because each red was repaired by
    # ADDING a row rather than by checking whether one existed. Python keeps the LAST
    # silently, so the file read as triple coverage while ONE row graded: `ruff` raised
    # `F601` on the SECOND and THIRD occurrences — `:607` and `:1663` in that tree — and
    # NEVER on the first, so a `:322:5 F601` is not a diagnostic ruff can emit.
    # `test_the_declaration_table_carries_no_duplicate_key` reads the table as SOURCE, so
    # it reds on the same tree. **Adding a row at THIS position re-creates the cascade** —
    # grep this dict for the key first. One file, one row.
    #
    # #12275: `test_candidate_recall_11901.py` (#12159) landed with three
    # untriaged URI mutations, which reds this gate on `main` in `test (d)` —
    # the same "module landed without its entry" shape as #9664 above. None of
    # the three is this guard's vacuity vector (a docker-half test silently
    # running embedded); each is a deliberate env control:
    #   :283  `test_search_graph_unions_the_derived_queries_into_one_id_keyed_dict`
    #         drives the REAL `extractor_v2.search_graph` against a STUB client
    #         (`StubSDK()` at :302 — no SDK is constructed and no DB is touched:
    #         `search_graph` reaches the client only through `tortoise_fts_query`).
    #         The LOAD-BEARING control for the assertion is `:284`'s
    #         `TORTOISE_API_URL`: `resolve_backend_mode` maps URI -> `real`,
    #         else API_URL -> `hosted`, else `embedded`, and `embedded` is the one
    #         label `_is_searchable_backend` refuses — so without `:284` the test's
    #         `degraded` would flip. The delenv at `:283` is outcome-neutral TODAY
    #         (an ambient docker/redis URI yields `real`, equally searchable, and
    #         nothing asserts the mode): what it does is pin the env-derived label
    #         path instead of inheriting one from the box. Do not read it as
    #         load-bearing for the assertion. Intent: the env control IS the point
    #         (the deliberately-unreachable probe class), not an embedded-lane switch.
    #   :875  the shared `_drive()` helper (DELIBERATE_URI): `main()` refuses a
    #         non-`docker://`/`redis://` URI BEFORE the fake SDK is built, so
    #         the scheme gate needs a docker-shaped value; the SDK is faked.
    #   :1132 a behavioural `main()` test (DELIBERATE_URI): same scheme gate, with
    #         port `:1` deliberately dead and every query routed to `_Sdk` (the
    #         site's own comment says so).
    # Match only the two reviewed continuation values.
    "test_candidate_recall_11901.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"',
        r'^monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*\n\s*'
        r'"docker://(?::falkordb@localhost:6379/recall_unit|:@127\.0\.0\.1:1/tortoise_test_matrix)"\)$',
    ],
    # #12523/#12588: the published-artifact canary sets an AMBIENT `TORTOISE_DB_URI`
    # (and DB_PATH/FALKORDB_HOST) to prove the install-and-run child STRIPS it — the
    # mutation IS the point (DELIBERATE_URI): without a value in the parent env there
    # is nothing to strip, and the test would pass over a command that silently
    # inherits a runner's target instead of measuring a new user's default.
    # The arm is bound to THIS site's literal value on purpose: an unanchored
    # `setenv("TORTOISE_DB_URI"` arm would authorize any future one-line setenv in this
    # 5.3k-line file (`wc -l` → 5256 at this head), which the entry 10 lines above
    # refuses to do for its own file.
    # ⛔ ONE key, not three. At `a808f9f8ba` the file carried TWO rows for this file and
    # `#12628` collapsed them again on main (this branch rebased onto the collapsed base),
    # so the state the FIRST commit had to repair was three: `#12588` (the `#12523` triage) added the
    # first, and `#12555` then added a SECOND over it — NOT from a base that predated it,
    # which is measurable: `git show 76b25fcfd1:tests/test_uri_env_mutations_declared.py
    # | grep -c '"test_published_artifact_canary.py":'` → **1** (that parent is `#12551`),
    # while `git show a808f9f8ba:…` → **2**, and `#12555`'s own diff ADDS the
    # "MAINLINE TRIAGE, not a site this PR added" key. So the base already held
    # `#12588`'s row and `#12555` re-declared it anyway. (The merged squash
    # `a808f9f8ba` does contain `#12588`'s squash `0f7f21c342` — its parent is
    # `76b25fcfd1`, already a descendant of it. `#12555`'s own branch head is not in this
    # clone, so its ancestry is UNMEASURABLE here, not absent: do not read a failing
    # `merge-base --is-ancestor` against a missing object as a "no".
    # Ancestry and tree-content are different instruments: a grep of the
    # squash's tree finds both rows because that tree is the parent's tree plus the
    # branch diff, which says nothing about what the branch saw. Do not cite either one
    # alone.) And `#12422`'s
    # canary had in fact merged at 01:32:47Z, hours BEFORE the triage at 05:13:00Z —
    # not after it. A later literal key SILENTLY REPLACES an earlier one at runtime, so
    # the rows looked additive and were not. `ruff`'s F601 reads the repeat as a lint
    # error, which is what surfaced it. Consolidating NARROWS as well as de-duplicates,
    # on purpose: both rows at `a808f9f8ba` carried this pinned literal, while this
    # branch's first commit carried a KEY-ONLY arm
    # (`r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'`), which the entry above refuses
    # — so the surviving row is the narrower one. The prose each carried, kept:
    # the site is `test_install_and_run_strips_ambient_tortoise_env`, which PLANTS an
    # ambient `TORTOISE_DB_URI` precisely so it can be shown to be STRIPPED before the
    # canary measures the default path a new user gets (an ambient URI inherited from
    # the runner would point the command elsewhere and turn a broken artifact green);
    # the value IS the test input and nothing dials it: this test's own runner is the
    # hand-rolled `_Capture`, a `_Runner` subclass that reads the env mapping it was
    # called with and delegates to `_Runner`, which records argv and returns scripted
    # `CompletedProcess` results — so every command `install_and_run` issues HERE goes
    # through the injected runner and opens no socket.
    # Scoped to THIS test on purpose: the MODULE is not subprocess-free. Other tests in
    # it use plain-function runner stubs, and
    # `test_the_DEFAULT_runner_is_plain_subprocess_run_and_keeps_the_output` really
    # spawns a child through `subprocess.run`. None of them read `TORTOISE_DB_URI`, and
    # this `setenv` is function-scoped, so no child can inherit the decoy — which is the
    # property the classification rests on.
    # Every site is a function-scoped `monkeypatch`, auto-undone by pytest at teardown,
    # so no lane flip leaks into a later module. DELIBERATE_URI — and the value is
    # PINNED, because this module holds exactly ONE site. The table's precedent for a
    # PINNED value: `test_11070_source_prose_repair.py` (THREE sites, all the same literal),
    # and — historically — the since-deleted `test_7949_capstone_measure.py` (one site, like
    # this one);
    # `test_rerank_calibration_12297.py` pins its URI setenv and rides that row's
    # KEY-ONLY `delenv` arm for its two `delenv` calls. A bare
    # `setenv\(\s*"TORTOISE_DB_URI"` arm would auto-authorize a FUTURE,
    # differently-intentioned URI setenv in a module whose whole design is "nothing here
    # touches PyPI"; with the literal pinned, such a site reds and forces its own triage.
    "test_published_artifact_canary.py": [
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*"docker://:x@localhost:6379/other"'],
    # #9567 capstone: the D11/D12 quota case forces the EMBEDDED lane (delenv
    # the URI, then pin TORTOISE_DB_PATH to a tmp_path db) so the gate's count
    # never rides a shared server graph. The delenv IS the point; the
    # fixture-param monkeypatch auto-restores (no lane leak).
    "test_9567_record_capstone.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #8447 truncation marker: the end-to-end half of the suite seeds a real
    # store and applies a real `limit` to it, so it forces the EMBEDDED lane
    # (delenv the URI, then pin TORTOISE_DB_PATH to a tmp_path db) — a URI
    # redirect would fold the "20 matches, limit=5" measurement onto a shared
    # server graph whose match count the test does not control, which is
    # exactly what the marker is asserted against. The delenv IS the point;
    # the fixture-param monkeypatch auto-restores (no lane leak).
    "test_8447_truncation_marker.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #8447 (the OTHER half of the contract): `issue_insight` is asserted on the
    # PRE-cut population of a real store, so it must own the store — a URI
    # redirect would fold the "12 matches, limit=2" measurement onto a shared
    # server graph whose match count the test does not control. The delenv IS
    # the point; the fixture-param monkeypatch auto-restores (no lane leak).
    "test_8447_issue_insight_truncation.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #2724 churn-wave hygiene (2026-09-09): the two #2600 Phase 1 Task 1
    # apikey-verify unit tests (TestRegistryApikeyVerifyRawCreatedBy at
    # :163/:184) force the embedded lane (delenv the URI, then pin
    # TORTOISE_DB_PATH to a tmp_path db) — the delenv IS the point, and the
    # fixture-param monkeypatch auto-restores at teardown (no lane leak).
    "test_attribution_actor.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],  # embedded lane via delenv (the test_billing pattern — db_path-pinned store, so the constructions never ride the URI)
    # #10180: the promote verb's suite asserts NAMED-GRAPH semantics — it
    # seeds `graph_name=f"org_{team}"` and reads it back through the onboarding
    # projection, whose existence verdict probes the server-wide listing. Epic
    # #1647's docker-lane redirect (with a `TORTOISE_DB_URI` in the ambient
    # env) flips the fixture's explicit-`db_path` construction onto the lane
    # server AND hash-renames the graph, so the seed lands under
    # `test_promote_<hash>` while the test reasons about `org_{team}`: absent
    # from the listing, verdict False. Three of the file's own tests red on
    # every CI shard (measured: green embedded, RED with the URI set). The
    # delenv IS the point; the fixture-param monkeypatch auto-restores at
    # teardown (no lane leak).
    "test_10180_promote_default_graph.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # The audit CLI error path supplies an unreachable URI to check redaction.
    "test_audit.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"',
        r'^monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*f"docker://:\{secret\}@127\.0\.0\.1:1/tortoise"\)$',
    ],
    "test_billing.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #7983: the read ledger's default path is keyed by the STORE TARGET (URI +
    # graph name), so this test drives two different URIs and the unset case to
    # prove two graphs on one host do not pool into a single ledger. The
    # setenv/delenv IS the point — the assertion is about WHICH ledger path the
    # key resolves to — and the fixture-param monkeypatch auto-restores (no leak).
    "test_read_ledger.py": [r'monkeypatch\.(?:setenv|delenv)\(\s*"TORTOISE_DB_URI"'],
    # #2291 battery campaign (hermetic per-run store tests force the
    # embedded lane; the delenv IS the point — a URI redirect would fold
    # graphs per test):
    "test_body_cap_sweep.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],  # #2032: embedded lane via delenv (the test_billing pattern — registry-lane determinism for register/agent mints)
    "test_graph_storage.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],  # #5331: embedded lane via delenv (the test_billing pattern — the fixture pins TORTOISE_DB_PATH to a tmp_path db, so the construction never rides the URI)
    "test_bridge_mcp.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*""'],
    "test_selfhost_health_probe_executor.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*""'],  # #3331: the probe-lane behavioural tests force the EMBEDDED lane (setenv "" IS the point — the selfhost health handlers are driven without a live server; the fixture-param monkeypatch auto-restores, no lane leak)
    "test_onboarding_selfhost_w12.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*""'],  # #2007 W12: the `db_env` fixture (:71) and `_client` (:471) force the EMBEDDED lane (setenv "" + TORTOISE_DB_PATH to a tmp_path db — the selfhost lane is embedded-only and the env control IS the point; both sit in fixture/helper bodies whose monkeypatch auto-restores, no lane leak)
    "test_chain_enforcer.py": [r'monkeypatch\.delenv\("TORTOISE_DB_URI"'],
    "test_github_index_lifecycle.py": [r'monkeypatch\.delenv\("TORTOISE_DB_URI"',
                                        r'monkeypatch\.setenv\("TORTOISE_DB_URI",\s*"docker:'],
    "test_commit_schema.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    "test_ep_directed_nand.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],  # MCP-tool + SDK shared-store contract (PR #1684)
    "test_ep_mitigation.py": [r'os\.environ\[\s*["\']TORTOISE_DB_URI["\']\]\s*=',
                               r'os\.environ\.pop\(\s*["\']TORTOISE_DB_URI["\']',
                               r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],  # #2315: docker-lane EP mitigation tests force the URI (the setenv IS the point — live-EP delta + schema-reject assertions against the real server)
    "test_extractor_reliability.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # The registry probes use the URI as a cache key, inline or wrapped.
    "test_hosted_api.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"',
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*\S',
    ],
    "test_issue_4010_sessions_unlimited.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],  # #4010: resolver/clearing unit tests force the embedded lane (db_path-pinned store; the delenv IS the point — no lane leak, monkeypatch auto-undo)
    "test_mcp_client.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*""'],
    # #10605: the bridge's real-daemon interop test forces the EMBEDDED lane for
    # the same reason as its client-side sibling above — the in-process daemon
    # must not retry-connect to a test container that is not running.
    "test_mcp_bridge.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*""'],
    "test_mcp_http.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    "test_mcp_server_auth_modes.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #4488: the embed-metering tests force the EMBEDDED registry lane (the
    # delenv IS the point — the local ``reg_org`` fixture pins TORTOISE_DB_PATH
    # and drives the real writer+reader in ONE store, because ``metering._reg_sdk``
    # resolves the registry from that path; a URI redirect would split the write
    # from the read and the test would prove nothing). The fixture-param
    # monkeypatch auto-restores at teardown, so no lane leaks into a later
    # docker-lane test (the test_metering_period_window.py precedent).
    "test_embed_metering.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #4489: the registry-lane ledger fixture forces the EMBEDDED lane (the
    # delenv IS the point — the fixture pins TORTOISE_DB_PATH so the writer and
    # reader address the same store; a URI redirect would split them). The
    # fixture-param monkeypatch auto-restores at teardown (no lane leak).
    "test_retrieval_metering.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    "test_metering.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #3825: the metering-WINDOW tests force the EMBEDDED registry lane (the
    # delenv IS the point — the fixture puts a real billing anchor on an org's
    # `:Team` node and drives the ledger in the same store; a URI redirect
    # would split the anchor from the ledger and the test would prove nothing
    # about the writer). The fixture-param monkeypatch auto-restores at
    # teardown, so no lane leaks into a later docker-lane test.
    "test_metering_period_window.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    "test_migration_consumers.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    "test_onboarding_integration.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    "test_pack_state.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    "test_quota.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    "test_selfhost.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*""'],
    "test_selfhost_rest.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*""'],
    "test_selfhost_backup.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*""'],  # #8544: the lifespan + production-seam tests force the EMBEDDED lane (setenv "" IS the point — the selfhost daemon boots and dumps without a live server; the fixture-param monkeypatch auto-restores, no lane leak)
    "test_selfhost_volunteer_context.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*""'],  # #2103 (W4C) — selfhost volunteer forces the embedded lane (the selfhost_rest pattern)
    "test_turnstile_signup.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    "test_value_extractor.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #7760: the cross-embedded-DB isolation test forces the EMBEDDED lane (the
    # delenv IS the point — both ``TortoiseSDK(<path>)`` constructions must be
    # genuinely embedded, because on a URI-bearing session the path is redirected
    # to a server and derives a per-path graph name, so the ``(graph_name,
    # namespace)`` collision the test guards would not be exercised at all and it
    # would pass without the fix). The fixture-param monkeypatch auto-restores at
    # teardown, so no lane leaks into a later docker-lane test.
    "test_fallback_snapshot.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # ── DELIBERATE_URI: module-level live-FalkorDB probes (set + restore at
    #    import; the probe asserts the docker lane) ──────────────────────────
    # #8933: the identifier-preservation mechanism's live half. The probe sets
    # the lane URI, imports FalkorProjection, opens+closes it, and RESTORES the
    # previous value in a `finally` — so the three sites (set to `_LANE_URI`,
    # set back to `_old`, `pop` when it was unset) are one save/restore pair at
    # import, and DELIBERATE_URI is the point: the whole claim under test is that
    # RediSearch matches the written alias on a REAL FTS index, which no
    # pure-function test can observe. Nothing leaks into a later docker-lane
    # test, and an unreachable lane degrades to `LIVE = False` (skips), never to
    # a silently-embedded green (`requires_live`, #6673 probe pattern).
    "test_identifier_tokens_8933.py": [r'os\.environ\["TORTOISE_DB_URI"]\s*=', r'os\.environ\.pop\(\s*"TORTOISE_DB_URI"'],
    # #12360: `test_12360_underscore_or_terms.py` is the SIBLING of the 8933 module
    # above and copied its module-level live probe verbatim — including the
    # set/restore of `TORTOISE_DB_URI` — but not its declaration, which red-ed the
    # required `test (d)` shard with "undeclared TORTOISE_DB_URI mutation(s)"
    # naming `:65` (set), `:73` (restore) and `:75` (pop when it was unset). The
    # three sites are one save/restore pair at import and DELIBERATE_URI is the
    # point: the claim under test is that RediSearch stores `web_search` as ONE
    # term and the composite OR alternative retrieves it, which no pure-function
    # test can observe. An unreachable lane degrades to `LIVE = False` (the live
    # arms skip), never to a silently-embedded green, and nothing leaks into a
    # later docker-lane test.
    "test_12360_underscore_or_terms.py": [r'os\.environ\["TORTOISE_DB_URI"]\s*=', r'os\.environ\.pop\(\s*"TORTOISE_DB_URI"'],
    # #12184: the entity-row ranker's live half. `test_12184_ranker_entity_signals.py`
    # is the 8933/12360 shape a third time — a module-level live probe (set to
    # `_DB_URI`, restore the previous value in a `finally`, pop when it was unset:
    # 3 sites) plus an autouse per-test fixture that re-points the lane at THIS
    # module's own graph and restores it (3 more). DELIBERATE_URI is the point: the
    # claim under test is that entity rows are scored from the `:Subject` signals a
    # READER derives on a REAL FalkorDB index, so the ranker must be handed that
    # graph — no pure-function test can observe it. An unreachable lane degrades to
    # `FALKORDB_AVAILABLE = False` (the live arms `skipif`, they never run
    # embedded-green), and neither the probe's `finally` nor the fixture's restore
    # lets the lane leak into a later docker-lane test.
    "test_12184_ranker_entity_signals.py": [r'os\.environ\["TORTOISE_DB_URI"]\s*=', r'os\.environ\.pop\(\s*"TORTOISE_DB_URI"'],
    # #13722: the projection OPEN's round-trip count. `test_13722_projection_open_round_trips.py`
    # is the same 8933/12360/12184 shape a fourth time — a module-level live probe
    # (set to `_DB_URI`, restore the previous value in a `finally`, pop when it was
    # unset: 3 sites) plus a per-test `_live_uri` fixture that re-points the lane at
    # THIS module's own graph and restores it (3 more). DELIBERATE_URI is the point:
    # the claims under test are wire-level (`send_command` counts on a REAL
    # connection: one read is ONE round trip, a steady-state open is bounded) and
    # round-trip cost, which no pure-function test can observe — an embedded or
    # URI-less run would measure nothing and prove nothing. An unreachable lane
    # degrades to `FALKORDB_AVAILABLE = False` (the live arms `skipif`, they never
    # run embedded-green), and neither the probe's `finally` nor the fixture's
    # restore lets the lane leak into a later docker-lane test.
    "test_13722_projection_open_round_trips.py": [r'os\.environ\["TORTOISE_DB_URI"]\s*=', r'os\.environ\.pop\(\s*"TORTOISE_DB_URI"'],
    # #15138: the filing-quality measurement's live half. `test_15138_filing_quality.py`
    # is the same 8933/12360/12184/13722 shape a fifth time — a module-level live
    # probe (set to `_PROBE_URI`, restore the previous value in a `finally`, pop when
    # it was unset: 3 sites) plus the `proj` fixture, which re-points the lane at
    # THIS test's own throwaway graph and restores it (3 more). DELIBERATE_URI is the
    # point: the subject is what a REAL FalkorDB graph's `:Point`-only shape looks
    # like — the six classes the capture receipt reports are derived from counts a
    # server answers, so an embedded or URI-less run would classify nothing and
    # prove nothing. An unreachable lane degrades to `LIVE = False` (the arms
    # `skipif`, they never run embedded-green), and neither the probe's `finally`
    # nor the fixture's restore lets the lane leak into a later docker-lane test.
    "test_15138_filing_quality.py": [r'os\.environ\["TORTOISE_DB_URI"]\s*=', r'os\.environ\.pop\(\s*"TORTOISE_DB_URI"'],
    # #13903: the reachable-reads module's live half. `test_13557_13558_reachable_reads.py`
    # landed with an undeclared `sdk` fixture that re-points the lane at the store
    # the module itself probed (`monkeypatch.setenv("TORTOISE_DB_URI", _uri())`),
    # so `main` went red on this guard and thereby on the merge ref of every open
    # PR — the same class the #12360 rows above record. DELIBERATE_URI is the
    # point: the claims under test (commitments reached by asking, endings reached
    # by asking) are reads over a REAL store, which no pure-function test can
    # observe, and `_uri()` resolves the ambient lane URI first so the fixture can
    # never silently drag a docker lane onto an embedded database. `monkeypatch`
    # auto-restores at teardown, so nothing leaks into a later docker-lane test.
    # The module's other three `TORTOISE_DB_URI` mentions are READS — its probe's
    # `env_uri` capture, the probe's candidate list, and `_uri()`'s fallback — which are
    # not mutations and are deliberately not declared: a row that matched them would
    # silence a future mutation on those lines. (Measured: the module has FOUR mentions —
    # the `sdk`-fixture setenv the surviving row declares, plus the three reads above; an
    # earlier revision of this note named two of the three and still said "three", which is
    # the kind of count that cannot be checked and therefore rots.)
    # ⛔ MERGE NOTE (#13158 vs #13176): an auto-merge that keeps BOTH sides of a row
    # pair is a duplicate dict key, and the last one wins SILENTLY, so the guard would
    # have graded one row while the file showed two. The narrowed row is kept (it
    # anchors every arm at both ends, so it cannot silence a commented-out mutation)
    # and this copy is dropped rather than left to shadow it.
    # ⚠️ CORRECTION (measured 2026-11-20 via `git show 5fae3f4f6f --
    # tests/test_uri_env_mutations_declared.py`): an earlier revision of this note said
    # 5fae3f4f6f "landed its OWN unanchored declaration for this file". It did not, and
    # the sentence had inverted who was narrowed. That commit added the
    # `test_13034_currency_rule_reads_position.py` key with THREE `^`…`$`-anchored arms
    # — the single row this dict carries for that key today — so the #13158-vs-#13176
    # conflict is a DIFFERENT module from this one. The two competing copies on record
    # for THAT key were the BROADER ones and neither landed: #13146 is CLOSED and was
    # never merged, and #13164 merged as `082213c6a8` with an EMPTY diff for this file,
    # having dropped its own copy. One file, one row.
    "test_aggregative_facet_coverage.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])',
                                            r'monkeypatch\.setenv\s*\(\s*"TORTOISE_DB_URI"'],  # #2521: module-level live probe + per-test isolated-graph fixture (DELIBERATE_URI — probe/setenv IS the test input, mirrors #2518's entity-key pattern)
    # #2165 connected-assembly (merged via #2657): the assembly fixture/sdk
    # modules run a module-level live-FalkorDB FULLTEXT probe (set+restore at
    # import; DELIBERATE_URI — the probe asserts the docker lane) and a
    # per-test fresh-URI sdk fixture (monkeypatch.setenv IS the test input —
    # dedicated per-test graph, DELETED at teardown).
    "test_assembly_fixtures.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])',
                                    r'monkeypatch\.setenv\s*\(\s*"TORTOISE_DB_URI"'],
    "test_assembly_pure.py": [r'monkeypatch\.setenv\s*\(\s*"TORTOISE_DB_URI"'],  # _docker_sdk fixture: per-test fresh-URI graph (setenv IS the test input)
    "test_assembly_sdk.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])',
                              r'monkeypatch\.setenv\s*\(\s*"TORTOISE_DB_URI"'],
    "test_directional_impl.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])'],
    "test_directional_impl_fix.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])'],
    # #7108: module-level live probe (os.environ set + restore, DELIBERATE_URI —
    # the probe is what asserts the docker lane is reachable at all) + a per-test
    # fresh-URI fixture (raw os.environ set + save/restore) giving each test its
    # OWN graph, so the operator-scope assertions cannot see a neighbour's
    # residue. No monkeypatch site is declared, because this file has none.
    "test_7108_operator_scope_predicate.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])'],
    # #6151: the annotation band's graph read. Module-level live probe
    # (os.environ set + save/restore at import; DELIBERATE_URI — the probe IS
    # what asserts the docker lane, because the mechanism's whole claim is the
    # weight the READER derives from the dimensions stored on the node, which a
    # pure function test cannot observe: it is handed the value directly) plus a
    # per-test fresh-URI fixture whose `monkeypatch.setenv` auto-restores at
    # teardown, so no lane leaks into a later docker-lane test.
    "test_6151_annotation_band.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])',
                                      r'monkeypatch\.setenv\s*\(\s*"TORTOISE_DB_URI"'],
    # #8169: the SUPPORT direction's belief-level instrument — the same SHAPE as
    # its two siblings above (a module-level live probe with a `finally` restore
    # at import, plus a per-test fresh-URI fixture whose `monkeypatch.setenv`
    # auto-restores at teardown), and the same reason the probe exists: the claim
    # under test is the SETTLED posterior, which no pure-function test can
    # observe. DELIBERATE_URI.
    "test_8169_support_direction_moves_belief.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])',
                                                   r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    # C3-1 #2567: docker-lane coverage-loop tests — module-level live probe
    # (set + restore) + per-test fresh-graph fixture (the test_entity_key_
    # expansion pattern; the monkeypatch.setenv is auto-restored).
    "test_coverage_loop.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])',
                               r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    # C4 #2517: docker-lane source-session re-injection tests — module-level
    # live probe (set + restore) + per-test fresh-graph fixture (the
    # test_coverage_loop pattern; the monkeypatch.setenv auto-restores).
    "test_session_reinjection.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])',
                                     r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    "test_ep_directional.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])',
                               r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    "test_event_provenance.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])'],
    "test_entity_key_expansion.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])',
                                      r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],  # #2518 entity-key expansion: module live-FalkorDB probe (DELIBERATE_URI) + per-test docker force
    # #8658: the product hit's provenance keys. Module-level live-FalkorDB probe
    # (set + save/restore in `finally` at import, so nothing leaks — the raw-site
    # restoration guard is satisfied; DELIBERATE_URI because the probe IS what
    # asserts the docker/FTS lane is reachable, and a URI-less run would prove
    # nothing about a read path that only exists there) + a per-test
    # `monkeypatch.setenv` fresh-graph fixture (setenv IS the test input — each
    # test gets its OWN graph, auto-restored at teardown).
    "test_8658_product_hit_provenance.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])',
                                              r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    # #2683 Slice A arm WIRING: the same shape as the two siblings above and as
    # `test_time_aware_eval_2520.py` — a module-level live-FalkorDB probe (set +
    # save/restore in `finally`, so nothing leaks; DELIBERATE_URI because the
    # probe IS what asserts the docker/FTS lane is reachable, and an embedded run
    # would prove nothing about a seam that only exists there) plus a per-test
    # `monkeypatch.setenv` fresh-graph fixture (the setenv IS the test input —
    # each test gets its OWN graph, auto-restored at teardown).
    "test_evidence_assembly_wiring_2683.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])',
                                                r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    # C6 #2520: time-aware query expansion — module-level live-FalkorDB probe
    # (set + restore) + per-test fresh-graph fixture (the test_coverage_loop
    # pattern; the monkeypatch.setenv auto-restores).
    "test_time_aware_sdk_2520.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])'],
    "test_time_aware_eval_2520.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])',
                                       r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    "test_time_aware_run_2520.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])'],
    "test_hnsw_vector_index.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])'],
    "test_ingest.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])'],
    "test_integration_search.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])'],
    "test_search_engine.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])'],
    # #9061: keyed by tests/-relative path — this module lives in tests/e2e/,
    # and a bare-name key matched it only because a lookup fallback stripped
    # the directory, which authorizes ANY same-named file in any directory (the
    # fallback is gone; `test_declaration_path_rejects_undeclared` pins that a
    # subdirectory twin is not authorized).
    "e2e/test_billing_upgrade.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])'],
    # ── DELIBERATE_URI: fixtures/tests that force the docker lane directly ──
    # #10164: the per-test `graph` fixture has TWO handles on one database — it
    # seeds a `:Document` through `proj` and then runs the migration through a
    # `TortoiseSDK`. `TortoiseSDK` resolves its target from TORTOISE_DB_URI
    # (`tortoise/sdk.py:7481`) and falls back to the EMBEDDED path (`:7502`),
    # while the fixture's `_live_uri()` fell back to the provisioned legacy
    # service — so on a URI-less lane (every tier-2 leg) the seed and the
    # migration landed in two DIFFERENT databases and 19 cases reported "0
    # node(s) relabelled" on a migration that is green. The setenv IS the fix:
    # it makes the SDK FOLLOW the graph the fixture seeds (the `test_ingest.py`
    # shape), so the cases still RUN on both lanes instead of skipping. The
    # fixture-param monkeypatch auto-restores at teardown — no lane leaks.
    "test_5140_d10_relabel_migration.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    "test_consolidation_4way.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    "test_doctor.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    # #3065 (bounded-socket resolver): the indexer case FORCES the docker lane
    # (setenv IS the input — the real `_graph_entity_keywords` construction must
    # be observed carrying the resolved read bound, and a URI-less construction
    # would take the embedded lane and prove nothing), and the doctor-probe case
    # STRIPS the env URI (DELIBERATE_EMBEDDED_LANE — the probe is driven by an
    # explicit `--db`, so a leaked ambient URI must not shadow it). Both sites
    # are the fixture-param monkeypatch, which auto-restores at teardown — no
    # lane leaks into a later docker-lane test.
    "test_bounded_raw_clients_3065.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"',
                                          r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #8486: the ingest-cost profiler's arm tests, grouped by INTENT and
    # deliberately without a site count: this comment has carried one before and
    # gone stale, because every round that adds a site leaves the number behind.
    # The regexes below are site-CLASS patterns, so a new site of either kind is
    # already authorised; the prose's job is the WHY, and a count is a snapshot
    # of the file, not of the intent.
    #   * DELIBERATE_URI `setenv`: the ambient URI is the test INPUT. It is what
    #     selects the server arm (`run_main` promotes it), it is the state an
    #     explicit `--db` must outrank, and an INVALID value is set there to
    #     pin that the promotion validates what it promotes.
    #   * DELIBERATE_EMBEDDED_LANE `setenv("")`: an EMPTY ambient URI is the
    #     repo's documented way to say "embedded", so such a site pins the
    #     embedded arm and belongs to this group, not the one above.
    #   * DELIBERATE_EMBEDDED_LANE `delenv`: forces the embedded arm for its
    #     start-budget floor, its constructor shape and the no-URI report arm.
    # No server is contacted on any of them (the SDK is a stub) and every site
    # takes the fixture-param `monkeypatch`, which auto-restores at teardown —
    # no lane state leaks into a later test.
    "test_longmem_ingest_profile.py": [
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"',
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"',
    ],
    # #3892: the read-path status test points the endpoint at a DECLARED but
    # UNREACHABLE docker URI (127.0.0.1:1) to drive the `degraded` composite
    # without mocking `_get_proj` — the setenv IS the test input.
    "test_read_status.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    # #3554: the retrofit verb's `--uri` reporting test sets a docker:// URI so
    # `_get_proj` → `_derive_graph_name` has a graph name to resolve, while the
    # SDK itself is REPLACED by a fake module (`fake_sdk_module`) — nothing
    # connects, and the monkeypatch fixture auto-restores at teardown, so no
    # lane leaks. The setenv IS the test input, the same "pinned without
    # touching a server" shape as test_hosted_api.py's #2251 spy entry.
    "test_session_schema_3554.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    # #3039: the ACL admin-client decode pin forces a docker:// URI so
    # `_admin_client` takes the redis path; redis.Redis is stubbed, never
    # connects. The setenv IS the test input (deliberate docker lane).
    "test_from_uri_userinfo.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    "test_namespace_uri_mode.py": [
        r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])',
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"',
    ],
    # #7357: the ACL admin client only builds a client when a URI is present, so
    # this test FORCES a docker:// URI to reach `_admin_client()`, then replaces
    # `redis.Redis` with a dead stub — nothing connects and no server is touched.
    # The setenv IS the test input (deliberate docker lane), and the
    # fixture-param monkeypatch auto-restores at teardown (no lane leak).
    "test_7357_transport_legibility.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    "test_session_index_health.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    "test_tortoise_client.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])'],
    "test_2206_confidence_surfaces.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])'],  # #2206: module-level live-FalkorDB probe + per-test isolated-graph fixture (set/restore, never leaves a mutation)
    # #10137: the belief-order suite is the SAME shape as #2206's above — a
    # module-level live-FalkorDB probe (set + save/restore in `finally`, so the
    # import leaves no mutation) plus an autouse per-test isolated-graph fixture
    # (set before the yield, restore after, so no lane leaks into a later
    # docker-lane test). DELIBERATE_URI: the probe IS what decides whether the
    # module's cases run against a server at all — a URI-less probe would report
    # "unavailable" and skip every case on a lane that has one.
    "test_belief_order_10137.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])'],
    # ── E2E-8 conformance (Task 8): the leg env control IS the test input —
    #    the embedded leg delenvs the URI, the docker leg setenvs it (the
    #    E2E-1 pattern); declared so the guard stays green ────────────────
    "test_divergence_conformance.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"',
                                         r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    # DELIBERATE_URI: the docker-calibrated cross-lens test (T8 D9) forces
    # the docker lane — its setenv IS the test input.
    "test_cross_lens.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    # #1370: the subject-binding suite's URI-mode construction case forces the
    # docker lane so `_graph_report` takes its URI branch. The URI is
    # DELIBERATELY unreachable (port 16610) — the test pins the construction
    # contract (no positional db_path, namespace passed through) against a
    # spy SDK, so it never needs a server and proves nothing about one.
    # Fixture-param monkeypatch, so pytest auto-undoes at teardown (no lane
    # leak into a later docker-lane test).
    "test_subject_binding_1370.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    # ── Mixed lanes: CLI/HTTP surfaces force BOTH lanes deliberately ────────
    "test_cli_context.py": [r'monkeypatch\.(?:delenv|setenv)\(\s*"TORTOISE_DB_URI"',
                            r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])'],
    "test_cli_serve.py": [r'monkeypatch\.(?:delenv|setenv)\(\s*"TORTOISE_DB_URI"'],
    # ⛔ ONE `test_cli_config_show.py` row only. The #10726 fold carried the
    # #10655 row AND this lane's own row for the same module; both values were
    # byte-identical, so Python's last-key-wins discarded nothing — but ruff
    # reds the duplicate as `F601`, and the fold's `agent-infra-ci / lint` was
    # red at head because of it. The two rows are folded into the single entry
    # further down (same file, same value); deleting this one changes no
    # exemption.
    "test_extractor_v2.py": [r'monkeypatch\.(?:delenv|setenv)\(\s*"TORTOISE_DB_URI"'],
    "test_mcp_server.py": [r'monkeypatch\.(?:delenv|setenv)\(\s*"TORTOISE_DB_URI"'],
    "test_pipeline_cli.py": [r'monkeypatch\.(?:delenv|setenv)\(\s*"TORTOISE_DB_URI"'],
    "test_run_protocol.py": [r'monkeypatch\.(?:delenv|setenv)\(\s*"TORTOISE_DB_URI"'],
    "test_search_engine_gaps.py": [r'monkeypatch\.(?:delenv|setenv)\(\s*"TORTOISE_DB_URI"'],
    # ── Task 4 tripwire surface: the probe-flips unit test forces the
    #    docker lane via monkeypatch (DELIBERATE_URI — the env control IS
    #    the test input); the subprocess session tests pass env through
    #    subprocess env= and never mutate this process's environment ────────
    "test_tripwire.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    # ── #3458 main-red reconciliation (2026-09-13): these two sites were
    #    introduced by #3414 and #3056 and red'd every PR until declared.
    #    Both are deliberate, but NOT both DELIBERATE_URI — see the per-entry
    #    notes below (test_backup.py's :282 delenv is the embedded-lane case).
    # #3414: module-level live-FalkorDB probe (set + try/finally restore)
    # PLUS an autouse per-test isolated-graph fixture (set/restore); never
    # leaves a mutation behind.
    "test_3276_has_ep_measured.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])'],
    # #3056/#2974: the BGSAVE tests deliberately point the endpoint at a
    # URI (never the embedded defaults) — fixture-param monkeypatch, so
    # pytest auto-undoes every mutation at teardown. INTENT IS NOT UNIFORM
    # within this file: the `setenv` sites toward a URI are DELIBERATE_URI,
    # while `test_backup.py:282`'s `delenv("TORTOISE_DB_URI")` is
    # DELIBERATE_EMBEDDED_LANE — dropping the env control to exercise the
    # embedded-mode `"skipped:"` path IS the point of that test. The single
    # file-level entry cannot express both labels; recorded here so the
    # intent table is not read as claiming they are the same case.
    "test_backup.py": [r'monkeypatch\.(?:delenv|setenv)\(\s*"TORTOISE_DB_URI"'],
    # #7767: the restore-rollback suite forces the EMBEDDED lane for the same
    # reason #2944's wipe guard does — the behaviour under test is FILESYSTEM
    # rollback (the destination journal, DB and AOF dirs are renamed aside and
    # put back on a refusal), so under a URI the `FalkorProjection(path)`
    # redirect touches no file and every file assertion in the suite would be
    # vacuous. The delenv IS the point; the autouse fixture-param monkeypatch
    # auto-restores at teardown (no lane leak).
    "test_7767_restore_rollback.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #7935: the destination-lock suite forces the EMBEDDED lane for the same
    # reason #7767's rollback suite does — the subject is a flock on the
    # destination STORE's `<db>.tortoise-construct.lock` sidecar plus a
    # `<events>.restore.lock` sidecar, and the aside protocol is
    # filesystem-scoped, so under a URI the file assertions would be vacuous.
    # The delenv IS the point; the autouse fixture-param monkeypatch
    # auto-restores at teardown (no lane leak).
    "test_7935_restore_destination_lock.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #7951: the hosted-session fixtures force the EMBEDDED lane for the same
    # reason #7767's rollback suite does — the behaviour under test is the
    # JOURNAL (`derived = replay(journal)` around a session delete) against a
    # temp DB + temp journal, so an ambient docker URI would divert the graph
    # away from the journal the suite is about and every assertion would be
    # vacuous. The delenv IS the point; the fixture-param monkeypatch
    # auto-restores at teardown (no lane leak).
    "test_7951_delete_resurrection.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #5222/#5188 + #5222's hygiene gate: both files are HERMETIC (the SDK / the
    # reaper is faked, no server is contacted), and both force the embedded or a
    # test-pinned lane on purpose — the delenv/setenv IS the input, so the site
    # must not be read as riding the ambient URI.
    #   * backfill guard: `delenv` twice, so the run cannot inherit a developer's
    #     ambient URI and accidentally target a real graph (the guard under test
    #     resolves the namespace, not the URI path — #5188).
    #   * server hygiene: `setenv` points the teardown probe at the test matrix
    #     so the reaper's own path is exercised; fixture-param monkeypatch, so
    #     pytest auto-undoes it at teardown (no lane leak).
    "test_backfill_ghost_members_guard.py": [r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #4503: the edge-accounting guards control TORTOISE_DB_URI deliberately in
    # three places, and the env control IS the input in each:
    #   * two `delenv` sites force the EMBEDDED lane (DELIBERATE_EMBEDDED_LANE)
    #     so that a cap count read from a SECOND, EMPTY database is
    #     distinguishable from a legitimately-empty org. With the URI in place,
    #     `count_org_usage` resolves the `org_<org>` URI graph and the
    #     wrong-graph read these guards exist to catch would be invisible (both
    #     sides would agree).
    #   * one `setenv` (DELIBERATE_URI) pins that `_open_sdk` RESTORES a
    #     caller's URI — `main()` is called in-process, so a leaked mutation
    #     re-points the next invocation. Its assertion site is a READ
    #     (`==`) and is deliberately NOT declared (see the NOTE below).
    # Fixture-param monkeypatch throughout, so pytest auto-undoes every site at
    # teardown — no lane leak.
    "test_4503_edge_relationship_accounting.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"',
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    # NOTE: this entry used to carry a third arm,
    # `os\.environ\["TORTOISE_DB_URI"\]\s*=`, documented as covering "its
    # assertion site". The file's assertion is a READ and never needed
    # declaring — the arm matched only because the declaration census's
    # assignment arm also matched `==` (fixed above). Dropped with the
    # census fix so the entry declares exactly the three `setenv`/`delenv`
    # mutations the file actually makes (fixture-param `monkeypatch`, so
    # pytest auto-undoes each at teardown — no lane leak).
    # #11083 H10 (DELIBERATE_URI): `_sdk("--uri")` must bind the graph the
    # SDK actually opens — `TORTOISE_DB_URI`, because the constructor's first
    # positional parameter is the EMBEDDED store's file path — and must
    # RESTORE the caller's value afterwards (`main()` can be called in
    # process, so a leaked mutation re-points the next reader, the #5084
    # residue class). The setenv IS the test input: it plants the "previous"
    # URI the restore has to return to, and the fake SDK records what
    # `os.environ` holds at construction. No server is contacted (the SDK is
    # replaced), and the fixture-param monkeypatch auto-restores at teardown.
    "test_pack_logic_census_11083.py": [
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    # #4125/#8229: the operator-CLI test forces the EMBEDDED lane deliberately —
    # the target under test is a SCHEME-LESS `--db <path>` store, so the env
    # control IS the test input (a URI-shaped value would send the fixture write
    # through the #1647 test redirect to a server graph while the CLI reads the
    # embedded file — the exact lane divergence this declaration documents).
    # It is set BEFORE the fixture SDK is constructed, so both the write and the
    # CLI read address the SAME embedded store in every lane; the fixture-param
    # monkeypatch auto-restores at teardown (no lane leak).
    "test_4125_legacy_session_source_migration.py": [
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*\w+\)'],
    # #11070: the operator-CLI arms are driven against a deliberately UNREACHABLE
    # docker URI — `open_projection` is faked where an arm would reach it, and the
    # two arms that do not are refused BEFORE a connection, though not both at the
    # boundary: `--graph ""` exits 2 at the boundary, while the census arm's
    # non-Postgres `TORTOISE_RECORD_DSN` is refused INSIDE `open_record`, by
    # `record_dsn`, before any connection is attempted — that test's own docstring
    # says so plainly ("The real door is used here (no fake)"). So the value is a
    # placeholder that is never dialled, not a lane choice.
    # Three sites, one intent. DELIBERATE_URI.
    "test_11070_source_prose_repair.py": [
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*"docker://:x@127\.0\.0\.1:1/none"\)'],
    "test_server_hygiene_gate.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    # #3815: the mitigation-weight-move suite runs a module-level live-FalkorDB
    # probe (set + try/finally restore at import) PLUS an autouse per-test
    # isolated-graph fixture whose monkeypatch.setenv IS the test input — the
    # same shape as test_3276_has_ep_measured.py above, and it never leaves a
    # mutation behind (the probe restores in finally, pytest undoes the fixture).
    # DELIBERATE_URI.
    "test_3815_mitigation_moves_weight.py": [r'os\.environ(?:\["TORTOISE_DB_URI"\]\s*=|\.pop\(\s*["\']TORTOISE_DB_URI["\']|del\s+os\.environ\[["\']TORTOISE_DB_URI["\']\])',
                                             r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    # #2500: main() assigns os.environ["TORTOISE_DB_URI"] before constructing the
    # SDK, so the test pins the docker URI and restores it at teardown — the
    # comment at the site says the restore exists precisely because otherwise it
    # leaks a live-server URI into every later module (the sdk_factory lane flip).
    # DELIBERATE_URI: the setenv IS the test input.
    "test_2500_terminal_ep_backfill.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    # ⚠️ `test_9079_event_writers_journal.py` is declared ONCE, far below — see the
    # entry whose regex pins the CONTINUATION shape. `#9219`/`#9253` (`e9db05346`)
    # added the FIRST, BROAD entry for this file here, and `#9215`'s commit
    # (`03cefdbf92`) added the NARROW continuation row later — so last-wins kept the
    # NARROW pin and it was the BROAD row that was dead. ⛔ Getting that order
    # backwards inverts the conclusion: "the broad one came second" plus last-wins
    # reads as "the broad row won", which is the opposite of what happened. A
    # duplicated dict-literal key is also a hard `ruff` error (`F601`). ⛔ This
    # comment used to say the FIRST key wins and that the reviewed narrow pin was
    # "never in force"; a fresh review of `#12265` measured the opposite, and a dict
    # literal is LAST-wins. At `03cefdbf92` the effective entry
    # was the NARROW continuation pin (`:582`) and the entry that was silently dead
    # was the BROAD one (`:490`) — so no reviewed pin was bypassed and the harm was
    # the red `agent-infra-ci / lint` every PR inherited (#9259), plus a rationale
    # attached to the entry no reader was using. (`ruff`'s `F601` points at the
    # SURVIVOR — the repeated key — so following "which one did ruff flag" finds the
    # row that won; the loser has to be read out of the dict by hand, which is what
    # `tests/test_dod_5090_probe.py`'s duplicate-key scan now does across `tortoise/`,
    # `tools/` and `tests/`.) The #9219 rationale it carried is preserved verbatim at
    # the SURVIVING entry — the narrow continuation pin, the one that matches this
    # file's single mutation site (the `_run_indexer` restoration record) — not at the
    # dead broad row, which is gone. The quoted `#9197` rationale now sits at that
    # SURVIVING entry, not at the row that was shadowed.
    # #7017: the engine-probe suite is hermetic — every probe is injected, so
    # the URI's SOLE role is as the input to `graph_target_from_env()`, and the
    # endpoint-resolution tests set/del it precisely to pin which endpoint
    # `main` picks (the flag-override, TLS-refusal and malformed-port cases all
    # turn on the URI's shape). The env control IS the test input; every site is
    # a function-scoped `monkeypatch` call, auto-undone by pytest at teardown, so
    # no lane flip can leak. DELIBERATE_URI.
    "test_engine_probe.py": [r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"',
                              r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #8746: the SHARED-URI-DEFAULT refusal arm, on BOTH lanes. `drop_test_graph`
    # derives the default graph name from `tests/_embedded._uri_default_graph_name()`,
    # which reads TORTOISE_DB_URI from the environment with NO injection seam —
    # so the env control IS the test input, and the URI's PATH
    # (`/tortoise_test_matrix`) is the assertion: the name is inside the
    # canonical `tortoise_test` family (so the prefix gate admits it) yet must
    # still be refused. That refusal ALONE attributes nothing — the mint-shape
    # arm refuses it too — so the discrimination comes from a second probe whose
    # URI DEFAULT is itself a mint-shaped name (`/test_proj125_ab12cd34`):
    # refused with `db.calls == []`, then ADMITTED once the URI points
    # elsewhere. The `delenv` case is the
    # URI-LESS lane (live_proj runs there too, since it skips on a TCP probe):
    # with no URI the default-graph arm cannot fire at all, so the same test
    # pins the MINT-SHAPE arm that closes the class — a shared fixed name is
    # refused, a per-run one still reaches the guard. Every probe drives
    # `_FakeProj`, whose `db` only RECORDS calls, so no server is contacted; the
    # function-scoped `monkeypatch` restores the URI at teardown, so no lane can
    # leak into a later module. DELIBERATE_URI.
    "test_projection.py": [
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*_live_utils\.docker_uri\('
        r'"(?:tortoise_test_matrix|test_proj125_ab12cd34|test_proj125_cafebabe)"\)\)$',
        r'monkeypatch\.setenv\("TORTOISE_DB_URI", "docker://\[::1/x"\)$',
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"',
    ],
    # #8939/#8870: the lane-gate unit pins for the version-anchor live file. The
    # setenv is DELIBERATE_URI — a CONFIGURED docker URI is the test input, and
    # the assertion is that `_live_uri()` uses it AS-IS instead of probing a
    # second endpoint to decide whether to run (the pre-fix gate probed the
    # legacy port and then dialled the URI). The two delenvs are
    # DELIBERATE_EMBEDDED_LANE — the URI-less cases: the docker-test-lane
    # fallback, and the no-endpoint-at-all skip that must route through
    # `_live_utils.LIVE_URI_SKIP_REASON` rather than a hand-written reason.
    # Every site is a function-scoped `monkeypatch` call, auto-undone by pytest
    # at teardown, so no lane flip can leak into a later module.
    # MIXED INTENT: DELIBERATE_URI + DELIBERATE_EMBEDDED_LANE.
    "test_8870_version_anchor_write_order.py": [
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"',
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # ── #9061: sites the census did not previously scan at all. Keys are
    #    `tests/`-relative because these live in a subdirectory, so they can
    #    never share a declaration with a top-level file of the same name.
    # The module-level LIVE-PROBE pattern the census docstring documents
    # ("save-restore: `_old_uri = os.environ.get(...)` captured and assigned
    # BACK in a finally"): `_PROBE_GRAPH` is installed before the import-time
    # FTS probe runs and the `finally` puts the saved `_OLD_URI` back. The
    # restore sites are declared as well as the set, because the census counts
    # every matching line — that is what makes the pairing auditable rather
    # than assumed. DELIBERATE_URI (the probe needs a THROWAWAY graph name, not
    # the embedded lane); the `monkeypatch` site is the function-scoped `sdk`
    # fixture, auto-undone at teardown.
    "longmem_eval/test_assembly_arm.py": [
        r'os\.environ\["TORTOISE_DB_URI"\]\s*=',
        r'os\.environ\.pop\(\s*["\']TORTOISE_DB_URI["\']',
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    # #9122/#9197's second writer (`python -m tortoise.session_indexer`).
    # `_run_indexer` re-sets `TORTOISE_DB_URI` to its OWN CURRENT VALUE — a
    # self-read identity — purely so `monkeypatch` has an undo entry to
    # register: `session_indexer.main()` writes the var DIRECTLY
    # (`tortoise/session_indexer.py:691` and `:714`), which monkeypatch would
    # never undo, leaking a dead endpoint into every module collected after this
    # one.
    #
    # It flips NO lane here, and this file's intents do not have a category for
    # that: the fixture stubs `tortoise.sdk.TortoiseSDK` to return the shared
    # `sdk_with_journal` and calls `_get_proj()` BEFORE `main()`, so the
    # PROJECTION the SDK dials is pinned before `--db` is written. The value
    # `main()` writes is still READ later in that same call — `extract_metadata`
    # → `_graph_entity_keywords` reads `TORTOISE_DB_URI` and dials it
    # (`tortoise/session_indexer.py:719` → `:328` → `:228`) — but against the
    # dead `localhost:1` endpoint that read only logs "graph entity keyword
    # lookup failed" (:296) and is swallowed, so it moves no lane. The row
    # carries the DELIBERATE_URI label because the census requires every
    # mutation line to be declared and has no restoration intent. NO precedence
    # assertion is pinned for this CLI anywhere: the #1349 arm's
    # `test_db_uri_env_restored_after_cleanup` covers the longmem_eval runner's
    # `_temporary_env_var`, a DIFFERENT CLI. Do not read this row as evidence
    # that `session_indexer --db` precedence is pinned.
    #
    # SITE CLASS: RESTORATION RECORD, not a lane switch (the `test_2500_terminal_ep_
    # backfill.py` shape). `_run_indexer` (:451) records the CURRENT
    # `TORTOISE_DB_URI` before calling `session_indexer.main()`, because `main()`
    # writes its `--db` value straight into `os.environ` (:691, :714) — the
    # fixture-param monkeypatch would then have nothing of its own to restore, and
    # every later module would inherit a dead endpoint (the sdk_factory lane
    # flip). #9219 declared this same site late (it redded the required `test (e)`
    # / `python-ci-gate` on `main` while the suite itself passed); that entry was a
    # DUPLICATE of this one and is removed (#9259). So the recorded value is the
    # AMBIENT one and this site forces NO lane; it is declared rather than exempted
    # because the census counts every mutation line, and a mutation it cannot see
    # is one nothing audits. LANE INTENT: DELIBERATE_URI — the mutation this record
    # guards is `main()`'s write of the deliberately-UNREACHABLE docker probe
    # `docker://:x@localhost:1/g` (the docstring's "deliberately-unreachable URI
    # probes" class). Nothing connects to it: `indexer_sdk` (:427) replaces
    # `TortoiseSDK` with a journal-backed fake and pre-builds the projection before
    # `main()` writes the var. Function-scoped `monkeypatch` — auto-undone at
    # teardown, so no lane leaks into a later module.
    #
    # Only the current endpoint may be recorded for restoration.
    "test_9079_event_writers_journal.py": [
        r'^monkeypatch\.setenv\("TORTOISE_DB_URI",\s*\n\s*'
        r'__import__\("os"\)\.environ\.get\("TORTOISE_DB_URI", ""\)\)$',
    ],
    # #13826: the write-gate file drives `tortoise.session_indexer.main()`, which
    # assigns `os.environ["TORTOISE_DB_URI"]` DIRECTLY — not through `monkeypatch`
    # — and `monkeypatch.undo()` restores only a key IT changed. So the site
    # re-registers the CURRENT value first, which is what makes the teardown put
    # back the endpoint `main()` overwrote (the same care the
    # `test_9079_event_writers_journal.py` row above takes, for the same reason).
    # The value pinned is whatever is already present, so the site cannot flip a
    # lane; it exists so a leaked live endpoint does not outlive the module.
    # Function-scoped `monkeypatch` — auto-undone. ⛔ `^`…`$`-anchored to THIS
    # row's one spelling: `_is_declared` matches each censused line on its own, so
    # a FUTURE site in the same file reds until it is triaged (#11083 — a looser
    # arm would ride along silently, which is the #942 vacuity vector this census
    # exists to catch).
    "test_13826_write_gate.py": [
        r'^monkeypatch\.setenv\("TORTOISE_DB_URI", os\.environ\.get\("TORTOISE_DB_URI", ""\)\)$'],
    # The arm's `--db` scoping tests (#1349 isolation): an explicit `--db` must
    # beat a stale `TORTOISE_DB_URI`, so the stale value is set to a DIFFERENT
    # endpoint and then the store's own `_temporary_env_var` proves the scoped
    # value wins and is restored. MIXED INTENT: the `setenv`s are
    # DELIBERATE_URI (the stale env IS the input); the `delenv` is
    # DELIBERATE_EMBEDDED_LANE — it establishes the no-stale-URI baseline that
    # the first arm asserts against. All function-scoped `monkeypatch`, so no
    # lane flip can leak into a later module.
    "longmem_eval/test_vector_arm.py": [
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"',
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #9192: the two-tenant record lane forces the EMBEDDED lane (delenv the URI
    # + TORTOISE_DB_PATH pinned to a tmp_path db) so both tenants' registry
    # graphs, their `tk_` keys and the armed JSONL journal live in ONE hermetic
    # store — the assertions are about which `(org_id, graph_id)` the record is
    # filed under, and a URI redirect would put the auth-path registry read on a
    # shared server graph the fixture never seeded. The delenv IS the point;
    # the fixture-param monkeypatch auto-restores (no lane leak).
    "test_9192_tenant_armed_by_request.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #9889: the three capstone probes read `TORTOISE_DB_URI` for the graph URI
    # they census, so `main()` cannot run without one — the `setenv` sites point it
    # at the deliberately-UNREACHABLE `docker://:@127.0.0.1:1/tortoise_test`
    # (DELIBERATE_URI: nothing connects, every graph read is stubbed at the seam
    # the probe calls, and the URI is the test input that the probe's own
    # refusal/measurement branch depends on) — and `test_the_e2a_probe_refuses_a_
    # run_with_no_backend` `delenv`s it (DELIBERATE_EMBEDDED_LANE: the absent-URI
    # fallback IS what the refusal must catch). Both function-scoped, auto-undone
    # at teardown.
    "test_9889_capstone_probes.py": [
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"',
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # ⛔ NO second `test_9079_event_writers_journal.py` row here. This branch had
    # added the BROAD form (`r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'`) at
    # this anchor, while `main` carries the NARROW one above and deliberately
    # removed the broad row for good reason: Python's last-wins dict semantics
    # mean the LATER (broad) row WINS — a duplicate key is an active override,
    # not a harmless no-op — and ruff flagged it `F601`, so
    # the merge product was TWO identical keys — a repo-wide `ruff check .` red
    # (#9089 review) — and, had ruff allowed it, this row winning would have
    # silently RE-WIDENED the exemption `main` narrowed. Removing it changes no
    # exemption: `main`'s row covers the site.
    # #5052/#7871: the claim pilot's CLI contract test delenvs the store URI (and
    # the hosted URL) to exercise the UNSET-STORE REFUSAL — `main acquire` must
    # return rc 2 ("cannot answer") rather than let the SDK fall back to a default
    # target, where an empty read is indistinguishable from "nobody holds this".
    # DELIBERATE_EMBEDDED_LANE: no graph is ever reached — the tool refuses BEFORE
    # any query — so nothing rides the URI and no docker-half coverage is claimed.
    # The `monkeypatch` arg is function-scoped and auto-restores (no lane leak).
    "test_work_claim.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #10463/#10468: the S3 prior-ablation probe's `main()` refuses when either
    # prerequisite is unset, and those two refusals are the ONLY behaviour these
    # tests reach — every graph read below them (`run_arm`, `corpus_state`,
    # `load_census`, `show`, `head_sha`, `assert_clean_tree`) is stubbed, and the
    # one run that is allowed past them stubs `run_arm` outright. So the URI here
    # is a PRESENCE input the refusal branch reads (`os.environ.get(
    # "TORTOISE_DB_URI")` in the probe's `main()` guard), never a connection:
    # DELIBERATE_URI for the `setenv` sites (a configured lane is the input that
    # lets the run reach the refusals it is testing — nothing connects), and
    # DELIBERATE_EMBEDDED_LANE for the `delenv`, which is the missing-URI refusal
    # ITSELF (r6 F3: a keyless/URI-less run must exit 3 leaving no `--out` on
    # disk, so the absent URI is exactly what the assertion is about).
    # A docker-half green is not claimed for any site: no graph is queried.
    # Function-scoped `monkeypatch`, auto-undone at teardown (no lane leak).
    "test_s3_prior_ablation.py": [
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"',
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #10726: `tortoise config show` is a REPORTER — it resolves the URI and
    # prints what it found, so every case here sets TORTOISE_DB_URI purely as
    # the report's INPUT and nothing connects (DELIBERATE_URI in the
    # "deliberately-unreachable URI probe" sense: a `docker://…:16379` that is
    # never dialled, a scheme-less DSN the resolver REJECTS, `""`/`"   "` for the
    # unset/whitespace branches, and one masked-password case). The module
    # landed inside the #10726 fold without its entry, which red'd the required
    # `test (h)` leg. Every site is the fixture-param monkeypatch, so pytest
    # auto-undoes at teardown — no lane leak into a later docker-lane test.
    # #10655 `tortoise config show`: the URI VALUE is the input under test — a
    # scheme-less DSN, an empty string, white space, a docker DSN with
    # user:password, a query-string credential — because the verb's whole job is
    # to classify the target and MASK its credentials. DELIBERATE_URI: several
    # sites deliberately probe a docker DSN, and every site needs the lane the
    # value names rather than the ambient one (a redirect would fold the masked
    # DSN onto the lane's own URI and the assertion would observe the ambient
    # target instead of the one under test). Nothing connects: `config show` is a
    # REPORT of the resolved target, so a docker-half green is not claimed for
    # any site. Function-scoped `monkeypatch`, auto-undone at teardown (no lane
    # leak) — including the site that replaces a RAW `os.environ[...] = ...`
    # whose `finally: del` is a DELETE, not a restore: the site never puts the
    # ambient value back, which is the shape this module's second guard reds
    # (the #2062 pop-without-restore class). ⚠️ In THIS module that shape could
    # not have reached a later test — the autouse `_isolated` fixture removes the
    # URI with `monkeypatch.delenv` before every test and its teardown restores
    # the ambient value — so the red was the mutation SHAPE, not an observed
    # lane flip. Do not cite it as a measured leak (review finding, baf951165).
    "test_cli_config_show.py": [
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    # #14936 (`test_14936_mitigation_modulator.py`) — DELIBERATE_URI, four sites, and
    # the RESTORE is why none of them is the #2062 leak: the module-level probe writes
    # `os.environ["TORTOISE_DB_URI"]` at IMPORT (to decide whether a graph answers), and
    # its `finally:` puts the previous value back — or `os.environ.pop`s the key it
    # created when there was none before — so the process-global state is identical after
    # the probe whether it connected or not. The fourth site is the live class's
    # function-scoped `monkeypatch.setenv`, auto-undone at teardown.
    # ⚠️ This row closes the red #14318 records (four of the seventeen sites it listed;
    # #15666 landed them undeclared). It is here rather than in a separate PR because
    # `tests/test_uri_env_mutations_declared.py` is in THIS change's diff and the harness
    # refuses a lane report that records a failing suite, so a disclosure alone could not
    # land. The classification is the SUBJECT-side reading: the URI VALUE is what the
    # probe measures against (a docker DSN it may or may not reach), never an ambient
    # target a test claims coverage on.
    "test_14936_mitigation_modulator.py": [
        r'os\.environ\[\s*"TORTOISE_DB_URI"\s*\]',
        r'os\.environ\.pop\(\s*"TORTOISE_DB_URI"',
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    # #11112/#11113 `turn_parity_census`: the FOUR sites here are the helpers that
    # build a REAL embedded store (`_embedded_store_with_tortoise`, its EMPTY
    # twin — a default bind, i.e. one `(:Meta)` and ZERO Points, nothing seeded
    # and nothing drained — the TWO-graph fixture the `--expect-empty` LIMIT pin
    # needs, and the NO-node fixture the lost-store refusal needs), so the
    # presence pre-check, the write-freedom pins and the lost-store arm can be
    # measured against a real `GRAPH.LIST` (a fake cannot show that a typo'd
    # `--graph-name` mints `tortise`, nor that `ensure_indexes=False` alone still
    # does, nor that a 0-total-node store reads as LOST) — the embedded
    # lane is the test's SUBJECT, not a fallback, and the ambient URI has to be
    # out of the way or the epic-#1647 redirect would retarget an explicit
    # `--db-path` run onto the docker lane. DELIBERATE_EMBEDDED_LANE: nothing
    # here claims a docker-half green — the embedded store IS the measurement and
    # no server is ever dialled. Function-scoped `monkeypatch`, auto-undone at
    # teardown, so no lane flip reaches a later test.
    "test_10017_turn_parity_census.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #1677 `test_worker_topology.py`: the ONE site in this module, and the
    # mutation is the TEST'S INPUT, not a lane it claims coverage on. The gate
    # (`tortoise/worker_topology.py`) exists to classify the DB source, so
    # `assert_multi_worker_admissible()` with NO arguments — the production call
    # site — can only be driven by setting the environment: the URI is set to the
    # shared shape so the arm exercises the UNLANDED-GUARDS refusal (and the
    # monkeypatched supervisor probe) instead of the embedded one. DELIBERATE_URI,
    # and it claims no docker-half green: this file is DB-free and network-free by
    # design (no SDK, no FalkorDB, no Postgres — the same class as
    # `test_boot_regressions.py`), and NOTHING dials the value. Function-scoped
    # `monkeypatch`, auto-undone at teardown, so no lane flip reaches a later
    # test. The file was added without this row (#11575 review, P1): the census
    # redded on `core` while the PR's own evidence ran only its two suites.
    "test_worker_topology.py": [
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI"'],
    # #12523: `test_rerank_pool.py` (#12297's wiring suite) landed without this
    # row, which reds this gate on `main`. The `sdk` fixture deletes the URI and
    # pins `TORTOISE_DB_PATH` to a tmp_path db, so a REAL embedded store is
    # constructed and the read path's own composition (pool fetch, permutation,
    # the disclosed cap) is what is under test — a URI redirect would fold those
    # measurements onto a shared server graph whose pool contents this suite does
    # not control. DELIBERATE_EMBEDDED_LANE: the embedded store IS the measurement
    # (the #8447 pattern the fixture's own docstring cites) and nothing here
    # claims a docker-half green. Function-scoped `monkeypatch`, auto-undone at
    # teardown, so no lane flip reaches a later test.
    "test_rerank_pool.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #12523: `test_rerank_calibration_12297.py` (#12297's calibration harness)
    # landed without this row. Three sites, each the TEST'S INPUT rather than a
    # claimed docker-half measurement:
    #   :317  the `drive` fixture's shared `_go()` pins a DELIBERATELY
    #         UNREACHABLE docker DSN (`127.0.0.1:1` — the identical class as the
    #         since-deleted `test_7949_capstone_measure.py` above), so the run path's store
    #         presence check is satisfied while `sdk_mod.TortoiseSDK` is replaced
    #         by `_FakeSDK`. NOTHING dials the value, and a run whose refusal
    #         failed to fire still cannot fall back to an embedded graph on the
    #         shared default path. DELIBERATE_URI.
    #   :582  DELIBERATE_EMBEDDED_LANE: the URI is UNSET so the STORE refusal is
    #         AVAILABLE, and the assertion (`"TORTOISE_DB_URI" not in err`) proves
    #         the RERANK gate fired FIRST. The delenv is the discriminating control;
    #         `cal.run()` refuses at rc 3 BEFORE any store is built, so no graph is
    #         ever reached (the `test_work_claim.py` convention: a delenv that
    #         exercises an UNSET-STORE REFUSAL is the embedded bucket, never the
    #         docker one).
    #   :594  the mirror half: with `--allow-reranked-baseline` the rerank gate
    #         stands down, so the URI must be absent for the STORE refusal to be
    #         the one that fires (`"TORTOISE_DB_URI" in err`). Same control, same
    #         bucket — a `delenv` removes the docker lane; it never forces it.
    # Neither refusal test constructs a store and the fake is never dialled, so
    # nothing here claims a docker-half green. Function-scoped `monkeypatch`,
    # auto-undone at teardown. The delenv arm is key-only, so read what it
    # AUTHORIZES: any `delenv("TORTOISE_DB_URI"…)` whose KEY is on the same
    # physical line — including one whose `raising=` kwarg wraps. A merely
    # line-wrapped key or intervening comment is still discovered by the AST,
    # but does not match this same-line declaration.
    "test_rerank_calibration_12297.py": [
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*"docker://:@127\.0\.0\.1:1/',
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"'],
    # #12523 (second population): `test_env_file_divergence.py` landed AFTER the
    # issue was measured — it does not exist at `1f4b0bc277`, so the census the
    # issue was measured on was EXACT ("four sites in two files") and the
    # population has GROWN since. Measured at `c2e579e629`: this module alone
    # carries NINETEEN undeclared sites and NO row, and the
    # gate is all-or-nothing, so triaging only the four `#12297` sites would leave
    # `main` just as red.
    #
    # This module is a REPORTER, and every one of its 19 sites is the test's INPUT:
    # the value is fed to `config show`/`doctor`'s disclosure and attribution arms,
    # never to a store the site picks of its own — `:237/:723/:1124` run `config
    # show` only; `:1296/:1539/:1688/:1744/:1764/:1934` are REJECTED values (a
    # relative value never resolves); `:2083` is a scheme-less ABSOLUTE path that
    # DOES resolve (`daemon_db_target` -> `resolve_db_path(uri)`, rung `file-uri`),
    # i.e. the embedded-FILE lane — `config show` never dials it, which is why
    # nothing is graded; `:823/:1946` are redaction
    # subjects; `:1987` asserts a REFUTED wording. None is the #942 vacuity vector:
    # NO declared site claims a docker-half green.
    #
    # ⛔ Do NOT read that as "this module is DB-free" — it is NOT, and the
    # difference is load-bearing if you are triaging a NEW site here. `:1589`'s
    # `doctor` run DOES grade the docker lane (its DSN is deliberately unreachable,
    # which is why that site is DELIBERATE_URI rather than inert); doctor's Step 3
    # constructs a `TortoiseSDK`; any test that runs `doctor`/`config show` with no
    # URI falls through `resolve_db_path` to the import-time `DEFAULT_DB_PATH`
    # (`tortoise/config.py:31`, returned at its step 4 — resolved BEFORE the
    # `_isolated` fixture patches `HOME`); and
    # `tests/test_env_file_divergence.py:882` calls `mcp_server._get_sdk()`. So the
    # module IS store-touching. What makes its declared sites safe is the PER-SITE
    # intent above, never a DB-free premise.
    #
    # Its tortoise surfaces are `__main__`, `dotenv_file`, `config` and `mcp_server`
    # (whose `_load_dotenv` and `_get_sdk` are imported function-locally in the
    # tests), so a future site's class must be judged against what it REACHES.
    #
    # ⚠️ Read what this row AUTHORIZES, because it is a value-CLASS row and not a
    # line-exact one: the value shapes below (`DOCKER_URI`, `""`, whitespace-only,
    # `relative…`, `/tmp/…`, `alice:…`, `uri`/`str(target)`, and a bare delenv) are
    # auto-authorized for this file — INCLUDING a future site that reuses one of
    # those shapes. That is the point of a class pattern, and it is how PR #12537's
    # added `"   "` site is already covered. A value shape OUTSIDE them, or a
    # line-wrapped call whose captured line is the lvalue alone, reds and must be
    # triaged on its own.
    "test_env_file_divergence.py": [
        # the docker-lane-shaped value used as the file/env subject (:237 the
        # absent-key fill, :723 the shadowed-key attribution, :1124 the inert
        # file key) — DELIBERATE_URI, and NOTHING dials it.
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*DOCKER_URI',
        # an exported EMPTY value (:1510 the ladder's truthiness skip, :1611 the
        # side-attribution row, :1856 the blank-export blocker) — present but
        # inert, which is the state under test.
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*""\)',
        # a WHITESPACE-ONLY value (:2364 the lhs tests TRUTHINESS, the attribution
        # used to test `.strip()`, added by PR #12528). This class ALSO covers the
        # SEPARATE whitespace site that open PR #12537 adds in a new test in this
        # module — so #12537 needs no row of its own.
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*"\s+"\)',
        # a RELATIVE (scheme-less) target — the refusal/not-resolvable arm
        # (:1296 env side broken, :1539/:1688/:1764 attribution, :1744 the
        # shadowed shell value, :1934 the rejected-path legibility).
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*"relative',
        # an ABSOLUTE non-URI path (:1386 the provider-only-file case).
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*"/tmp/',
        # a credential-bearing value — the REDACTION subject (:823 the env value
        # leaking through the same arm, :1946 the credential-shaped rejected
        # path). The secret IS the input; nothing is dialled.
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*"alice:',
        # a local `uri` the test owns — and the TWO sites in this arm are NOT the
        # same case: :1589 pins a DELIBERATELY-UNREACHABLE docker DSN (a credential
        # carrying `#` makes the port cast fail), so `doctor` resolves it and grades
        # the DOCKER lane plus the redaction of its error row — DELIBERATE_URI;
        # :2083 is `str(target)` — a scheme-less ABSOLUTE path that DOES resolve
        # (`resolve_db_path` rung `file-uri`, the embedded-file lane); `config show`
        # never dials it, and its SHADOWING is what that row asserts.
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*(?:\buri\b|str\(target\))',
        # the URI UNSET at :1987 so a file-supplied bad value is attributed to the
        # FILE that supplied it, and the "cannot be loaded at all" wording this
        # test exists to REFUTE stays out of the report.
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"',
        # a docker-shaped URI used ONLY to drive the ladder to its `uri` rung in the
        # rung-table completeness pin (:2461) — `daemon_db_target()` RETURNS the
        # value, and neither that test nor any arm of this module dials it.
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*"docker://:pw@localhost:6379/g"',
    ],
    # #13158: `test_13034_currency_rule_reads_position.py` landed with SIX raw
    # URI mutations — at module scope and in an autouse fixture — and no entry
    # here, so this gate reds on `main` (run 44025094904, `test (j)`
    # 133859918399: the only failure in 4007 tests). It is the same "module
    # landed without its entry" shape as #9664 and #12275 above, on the very
    # file #13144 register(s) in ci-surfaces (the row #13146 proposed, and
    # which this line first named, was closed in #13144's favour) — a manifest
    # row cannot fix it, because this guard scans the FILES, not the manifest.
    #
    # All six are DELIBERATE_URI, and none is this guard's vacuity vector (a
    # docker-half test silently constructing embedded): the module's SUBJECT is
    # a LIVE Docker/FalkorDB graph, so the docker DSN is pinned at both entry
    # points and restored afterwards. Nothing here claims a docker-half green
    # on a URI it did not set.
    #   :66  the module-level `FALKORDB_AVAILABLE` probe. The pin IS the point:
    #        `DB_URI` is `_live_utils.docker_uri(...)`, the probe constructs a
    #        real SDK and runs `RETURN 1`, and the `finally` restores. Without
    #        the pin the probe would ride whatever ambient URI the box has, so
    #        the skipif would be decided by the environment rather than by a
    #        reachable Docker.
    #   :75/:77  the probe's restore pair — assign the saved value back, or pop
    #        it when the prior value was unset. A restore, not a second
    #        mutation; the pair is why the module-scope write cannot leak into
    #        a later test in the same process.
    #   :86  the `autouse` `_isolated_db_uri` fixture — seeds the same docker
    #        DSN per test so no case inherits an ambient one, and the assertion
    #        target is the graph `DB_URI` names.
    #   :89/:91  the fixture's restore pair (same save/restore contract, run at
    #        teardown).
    #
    # WHERE THE ARMS ARE NARROW, AND WHERE THEY ARE NOT — the two SET arms are
    # bound by NAME: `DB_URI` for the pins and the saved `_OLD_URI`/`_old` for
    # the restores. Each arm is anchored at BOTH ends with `^`…`$` (valid
    # because declarations are matched per STRIPPED line — see `_is_declared`;
    # ⛔ anchoring at both ends is NEW for this table: of its OTHER 189
    # patterns, only 11 end in `$` and 178 carry no `$` at all, and none of
    # those 11 also leads with `^` — so the unanchored prefix match is the
    # convention, `^`-leading is new too, and no other row anchors at both ends.
    # The leading `^` is load-bearing, not cosmetic: without it an
    # unanchored arm also matches INSIDE a commented-out line, because the
    # census regex has no comment awareness).
    #
    # ⛔ The honest LIMIT, stated rather than claimed away: the POP arm is bound
    # by NOTHING, and cannot be. `os.environ.pop("TORTOISE_DB_URI", None)` is
    # byte-identical whether it RESTORES a saved value or UNSETS the URI to
    # force the embedded lane — the #942 vacuity vector this guard exists to
    # catch — and that force-embedded spelling is live elsewhere in `tests/`
    # (`test_cli_context.py`'s `db_env` fixture). So a FUTURE
    # `pop("TORTOISE_DB_URI", None)` in THIS file is SILENCED by this row and
    # must be triaged BY HAND. The two SET arms are a real narrowing, not a
    # bound over the pop.
    #
    # Measured per ARM (appending each candidate to the REAL module source and
    # running the census over it) across the ELEVEN spellings the census can
    # see. TEN are REJECTED — each reds on a new site: a different literal
    # (`= "docker://…"`), `= _other`, `= DB_URI + ""`, `= _OLD_URI or ""`, a
    # bare `pop("TORTOISE_DB_URI")`, `pop(…, "")`, `monkeypatch.setenv`,
    # `monkeypatch.delenv`, `del`, and the same assignment COMMENTED OUT. The
    # eleventh, `pop(…, None)`, is AUTHORIZED — the LIMIT above, and the one
    # spelling this row leaks.
    # That scan is deliberately NOT cited for
    # `os.environ.setdefault("TORTOISE_DB_URI", …)`: it CANNOT distinguish
    # "authorized by this row" from "never censused" (both print as no
    # undeclared site), and the true answer is the second — `_MUTATION_RE` has
    # no `setdefault` arm, so reading the REGEX directly (not the scan) shows
    # the census never sees such a site in ANY file. That blind spot predates
    # this row and is unaffected by it; it is recorded here so a later reader
    # neither mistakes it for this declaration's doing nor reads this row as
    # covering it.
    #
    # ⛔ COLLISION, to be handled at merge — and the carrier is NOT the one
    # first recorded here. Two rows for one key is a duplicate dict literal:
    # `ruff` reds it (`F601 … Found 1 error`) and `test_dod_5090_probe.py`'s
    # duplicate-key scan reds it in the pytest shard, while at RUNTIME the
    # later key silently shadows the earlier anyway (#12631 is that class
    # landing for real on this very file).
    #   The row this entry originally named, #13146, is **CLOSED and was never
    #   merged** — superseded by #13144 (`3d437429e98d`), which is what actually
    #   registered `test_13034` in `ci-surfaces`. Measured at the entry's base:
    #   `git show origin/main:tests/test_uri_env_mutations_declared.py` carries
    #   NO row for this key, so #13146's broad arm can never land and cannot be
    #   replaced by these three. Its measurement is kept only as history: ONE
    #   unanchored arm (`os\.environ(?:\[…\]\s*=|\.pop\(…)`) authorized 8 of
    #   the eleven census-visible spellings — not all: `monkeypatch.setenv`/
    #   `monkeypatch.delenv`/`del` still red there, the `del` because that
    #   alternative is nested inside `os\.environ(?:…` and so cannot match
    #   `del os.environ[…`.
    #   The LIVE duplicate carrier is **#13164** (merged as `082213c6a8` on
    #   2026-11-17, AFTER this row landed, and it dropped its own loose copy — so the
    #   "if this PR lands after #13164 it MUST DROP this row" paragraph below is the
    #   pre-merge reasoning, kept as the record; the dict carries ONE row for this key
    #   today). Both roots it cleared were `test (k)` shard failures, and #13164's own
    #   message names them (`git show 082213c6a8`): the census counting a READ as a
    #   WRITE for `TortoiseSDK._hydrate_evidence`, pinned in
    #   `test_9124_declared_live_doors.py`, and the two raw `FalkorDB(...)` clients in
    #   `tools/text_gate_13099.py`, whose tool-site count
    #   `test_bounded_raw_clients_3065.py` pins — neither of which any row here can reach.
    #   On its branch it carried its OWN row for this key (that branch's `:482`) with
    #   two loose arms
    #   (`os\.environ\["TORTOISE_DB_URI"]\s*=` and
    #   `os\.environ\.pop\(\s*"TORTOISE_DB_URI"`). Measured, not inferred,
    #   at `d8790fd364f8` (the figures shift with any edit here, so they are
    #   pinned to the head they were taken on):
    #   `git merge-tree --write-tree --merge-base=3d437429e98d 34f80298a2bf
    #   d8790fd364f8` → tree `4453be273594`, in which the key occurs TWICE
    #   inside the one dict literal — `:482`, #13164's loose 2-arm row, and
    #   `:1346`, this row's anchored 3 arms.
    #   So the order is forced and the consequence is one-way: if this PR lands
    #   after #13164 it MUST DROP this row (never add a third), which is why
    #   the narrowing should instead be moved BEFORE that landing — #13164's
    #   `:482` row takes these three `^`…`$` arms and this row is dropped, so
    #   the tightening survives the merge instead of being lost with it.
    #   ⛔ RESOLVED (measured 2026-11-20): that order did not happen — #13164 landed
    #   second with an EMPTY diff for this file (see above), so this row is the one that
    #   supplied the anchored arms. The outcome is the same either way: one row, one file.
    "test_13034_currency_rule_reads_position.py": [
        r'^os\.environ\["TORTOISE_DB_URI"\]\s*=\s*DB_URI$',
        r'^os\.environ\["TORTOISE_DB_URI"\]\s*=\s*_(?:OLD_URI|old)$',
        r'^os\.environ\.pop\(\s*"TORTOISE_DB_URI",\s*None\)$'],
    # #13450: `test_13450_ep_position_axis_participation.py` — the same "module
    # landed without its entry" shape as the `test_13034` row directly above, on
    # a file copied from it: SIX raw URI mutations (module scope + autouse
    # fixture) and no declaration, so this gate reds on the PR head (#14600).
    # Nothing else can cover it — a `ci-surfaces` row cannot, because this guard
    # scans the FILES, not the manifest.
    #
    # All six are DELIBERATE_URI, and none is this guard's vacuity vector (a
    # docker-half test silently constructing embedded): the module's SUBJECT is
    # a LIVE Docker/FalkorDB graph, so the docker DSN is pinned at BOTH entry
    # points and restored afterwards. Nothing here claims a docker-half green on
    # a URI it did not set.
    #   :64      the module-level `FALKORDB_AVAILABLE` probe. The pin IS the
    #            point: `DB_URI` is `_live_utils.docker_uri(...)`, the probe
    #            constructs a real SDK and runs `RETURN 1`, and the `finally`
    #            restores. Without the pin the probe would ride whatever ambient
    #            URI the box has, so the `skipif` would be decided by the
    #            environment rather than by a reachable Docker.
    #   :86/:88  the probe's restore pair — assign the saved value back, or pop
    #            it when the prior value was unset. A restore, not a second
    #            mutation; the pair is why the module-scope write cannot leak
    #            into a later test in the same process.
    #   :97      the `autouse` `_isolated_db_uri` fixture — seeds the same docker
    #            DSN per test so no case inherits an ambient one, and the
    #            assertion target is the graph `DB_URI` names.
    #   :100/:102 the fixture's restore pair (same save/restore contract, run at
    #         teardown). ⛔ Re-derived at this head (#14671 review, P3) — READ
    #         from the file, never carried: `grep -n 'os\.environ'
    #         tests/test_13450_ep_position_axis_participation.py` -> `62, 64,
    #         86, 88, 96, 97, 100, 102` at this head, of which `62` and `96` are
    #         `.get` READS and the other six are the sites named here. ⛔ An
    #         earlier cut of this comment named `:63`/`:85`/`:87`/`:96`/`:99`/
    #         `:101`, and the reason it gave — "the file is one line SHORTER
    #         here" — was INVERTED: the commit that added the `_terminal_excluded`
    #         import at `:52` made the file one line LONGER, so those were the
    #         PREVIOUS head's numbers while the note claimed them as this one's.
    #         The GRADED part (the anchored regexes above) matches either way;
    #         only this explanation had drifted, which is why it is MEASURED
    #         here rather than re-worded.
    #
    # The arms are the sibling's, anchored the same way and for the same reason
    # (`_is_declared` matches each censused line on its own, so `^`…`$` keeps a
    # commented-out or near-miss spelling from riding along), and the same LIMIT
    # carries verbatim: the POP arm is bound by nothing —
    # `pop(\"TORTOISE_DB_URI\", None)` is byte-identical whether it RESTORES a
    # saved value or UNSETS the URI to force the embedded lane — so a FUTURE pop
    # in this file is silenced by this row and must be triaged BY HAND.
    "test_13450_ep_position_axis_participation.py": [
        r'^os\.environ\["TORTOISE_DB_URI"\]\s*=\s*DB_URI$',
        r'^os\.environ\["TORTOISE_DB_URI"\]\s*=\s*_(?:OLD_URI|old)$',
        r'^os\.environ\.pop\(\s*"TORTOISE_DB_URI",\s*None\)$'],
    # ── #14948 (wave 2): `test_13098_cypher_inventory.py` is GONE ──────────
    # Its one DELIBERATE_URI SET site went with the file; the table's key must be
    # removed too, or `test_uri_mutations_declared_files_exist` reds on a key that
    # resolves to no test module (a typo'd key silently exempts nothing).
    # ── test_verbatim_index_cohort_8429.py — DELIBERATE_URI, FIVE literal sites
    # #13290/#8429: the module landed with its five mutation sites untriaged, so
    # this register reds on them (`test_verbatim_index_cohort_8429.py:130/132/464/
    # 469/471`, four `^`…`$` patterns covering five lines). The intent is
    # DELIBERATE_URI — the test PINS ITS OWN SERVER
    # TARGET on purpose, because the defect it measures (a VERBATIM plain-`List`
    # embedding is invisible to the `Point` HNSW index) cannot occur on the
    # embedded lane at all: a store with no index would certify the fix by
    # measuring nothing (#8429's own "skips loudly" premise).
    #   * the module-level probe tries each seam in turn — the ambient value, the
    #     docker seam, the legacy seam (#6673: they publish on DIFFERENT ports) —
    #     and restores the ambient value in `finally`, so the lane it found is the
    #     base every cohort graph is derived from;
    #   * `_cohort_sdk` installs that URI for exactly the SDK CONSTRUCTION and
    #     restores it immediately — `TortoiseSDK(<uri>)` treats a positional as a
    #     PATH and the SDK reads `TORTOISE_DB_URI` at construction, so the env IS
    #     the seam here and `monkeypatch` cannot be used at module scope.
    # Both halves save and restore (`_old_uri`, `old`), which is why the sibling
    # restoration guard is satisfied without this row; only the DECLARATION was
    # missing. ⛔ ONE ARM PER STRIPPED LINE, `^`…`$`-anchored: `_is_declared`
    # matches each censused line on its own, so these four spellings are all the
    # row authorizes and a future site in the same file reds until triaged
    # (#11083 — a looser arm would ride along silently).
    "test_verbatim_index_cohort_8429.py": [
        r'^os\.environ\["TORTOISE_DB_URI"\] = _old_uri$',
        r'^os\.environ\.pop\("TORTOISE_DB_URI", None\)$',
        r'^os\.environ\["TORTOISE_DB_URI"\] = uri$',
        r'^os\.environ\["TORTOISE_DB_URI"\] = old$'],
    # ── test_13302_ended_read.py — DELIBERATE_URI, one SET site ─────────────
    # `e52460b55e78` (#13416) landed this module with its one mutation site
    # untriaged, so this register is RED on `main` for it — #12631's class again
    # (each PR green against the review base, the tip carrying both). The site
    # is the `sdk` fixture:
    #     monkeypatch.setenv("TORTOISE_DB_URI", _uri())
    # and it PINS the lane the module's own availability probe already found:
    # `_probe([...])` tries the ambient value, the docker seam and the legacy
    # seam in turn and returns the FIRST one that answered, as `_WORKING_URI`;
    # `_uri()` prefers the ambient value, then that measured lane, then the
    # docker seam. Without the setenv the `TortoiseSDK(...)` construction below
    # would inherit whatever the box holds — i.e. it could land somewhere the
    # probe never verified, which is the opposite of the reading this file
    # pins (a live Cypher read over a real store, so an embedded fake would
    # certify nothing). The mutation is the lane PIN, not a silent downgrade.
    # `monkeypatch` is the fixture param, so pytest auto-restores it and the
    # restoration guard is satisfied without any save/restore pair.
    # ⛔ Anchored to the whole stripped line, like every row above: a future
    # setenv of a DIFFERENT expression in this file is a different site and
    # must be triaged rather than riding along on this arm (#11083).
    "test_13302_ended_read.py": [
        r'^monkeypatch\.setenv\("TORTOISE_DB_URI", _uri\(\)\)$'],
    # ── test_paired_expansion_ab_2518.py — one EMBEDDED-LANE control and four
    #    DELIBERATE_URI sites ─────────────────────────────────────────────────
    # `f462ad3acbb4` (#13267) landed the same untriaged shape, so `main` reds on
    # four of these five spellings as well. Each site is a different intent and
    # one sentence does not describe them, which is why they are labelled here
    # one by one:
    #   `monkeypatch.delenv("TORTOISE_DB_URI", raising=False)` inside
    #     `test_the_dense_switch_refusal_fires_before_any_database_is_needed` —
    #     DELIBERATE_EMBEDDED_LANE, and the ABSENCE of a target IS the assertion:
    #     the tool must refuse the `TORTOISE_ENTITY_KEY_DENSE` lever with exit 3
    #     BEFORE it probes a database, so the case stays hermetic and an ambient
    #     docker/redis URI cannot make a refusal that was meant to be pre-probe
    #     silently depend on a reachable server.
    #   the module-level `_falkordb_available()` probe sets a `_probe`-suffixed
    #     URI (its OWN graph), then restores the captured `old` value — or pops
    #     the key when there was none — in a `finally`. DELIBERATE_URI, and the
    #     save/restore pair is what keeps the probe from leaking a lane into
    #     every later module in the process (#2084's class).
    #   `monkeypatch.setenv("TORTOISE_DB_URI", f"{uri}_{uuid.uuid4().hex[:10]}")`
    #     in `test_the_point_arm_reaches_the_lever_and_the_object_arm_cannot` —
    #     DELIBERATE_URI: the live pair runs against a PER-RUN namespace derived
    #     from the live URI, so the two arms write graphs this test owns instead
    #     of the shared env-URI graph. The per-run suffix is load-bearing, not
    #     cosmetic, which is why the arm is anchored to the `f"{uri}_…"` spelling
    #     and not to any `setenv("TORTOISE_DB_URI", …)` in the file.
    # Every site is `monkeypatch` or carries its own restore, so the sibling
    # restoration guard is satisfied; only the DECLARATION was missing.
    # ⛔ Anchored to the whole stripped line, per site: the four `os.environ`
    # spellings above are exactly the probe's three lines plus its restore, so a
    # future direct `os.environ` write in this module reds until triaged.
    "test_paired_expansion_ab_2518.py": [
        r'^monkeypatch\.delenv\("TORTOISE_DB_URI", raising=False\)$',
        r'^os\.environ\["TORTOISE_DB_URI"\] = f"\{uri\.rstrip\(\'/\'\)\}_probe"$',
        r'^os\.environ\["TORTOISE_DB_URI"\] = old$',
        r'^os\.environ\.pop\("TORTOISE_DB_URI", None\)$',
        r'^monkeypatch\.setenv\("TORTOISE_DB_URI", f"\{uri\}_\{uuid\.uuid4\(\)\.hex\[:10\]\}"\)$'],
    # ── test_13557_13558_reachable_reads.py — DELIBERATE_URI, one SET site ───
    # ⛔ ONE ROW, ONE FILE (#13886 merge). `1231060fd2` (#13833) landed this module
    # with its one mutation site untriaged and #13903 added a declaration for it; the
    # #13886 branch added another, and the merge produced FOUR rows under this key in
    # one dict — the duplicate-key gate (`test_the_declaration_table_carries_no_duplicate_key`)
    # reds on that, and had it not, Python would have kept only the last, so three rows
    # would have shown coverage while authorizing nothing. The three copies (this one's
    # original `\s*`-tolerant arm, the two unanchored ones at the head of the dict) are
    # dropped in favour of THIS row, which is the strictest of them.
    # The site is the `sdk` fixture:
    #     monkeypatch.setenv("TORTOISE_DB_URI", _uri())
    # and it PINS the lane the module's own availability probe already found: `_uri()`
    # prefers the ambient value, then `_WORKING_URI` (the first seam the probe got an
    # answer from), then the docker seam. Both reads under test are live Cypher over a
    # real store (`@_docker_only`), so an embedded fake would certify nothing and an
    # embedded re-point would make them untestable — the mutation is the lane PIN, not
    # a silent downgrade, and it must never be read as permission to redirect the file
    # to an embedded lane. `monkeypatch` is the fixture param, so pytest auto-restores
    # it and the sibling restoration guard is satisfied without a save/restore pair.
    # ⛔ Anchored to the whole stripped line, like every row above: a future setenv of
    # a DIFFERENT expression in this file is a different site and must be triaged rather
    # than riding along on this arm (#11083). Reformatting the call is likewise a
    # re-triage, not a silent pass. The arm also pins the VALUE (`_uri()`), so the
    # #11083 hazard — an arm wider than the site it was written for — cannot recur here.
    # ⛔ THIS IS THE ONLY ROW for this file (#12631): three lanes triaged #13903
    # concurrently and `main` ended up carrying three copies of this key, of which
    # Python silently kept the last — a duplicate dict key is a SHADOWED row, not a
    # stronger declaration, and the two it shadowed authorized nothing while reading
    # as coverage. If you are here to add a row, EDIT THIS ONE.
    # ⚠️ Do NOT restate the licence above as "the same ladder": `_uri()`'s fall-backs
    # are NOT byte-identical to the module probe's. That caveat, and the coverage counts
    # that make it checkable, are already recorded ONCE in this file — `#13886`'s block
    # above (`_uri()`'s own ladder is NOT byte-identical …, and its "Coverage of the
    # live-store reads" paragraph). Read them there; do NOT copy the digits here: those
    # counts are live (`test_13557_13558_reachable_reads.py` is an actively growing
    # module), so a second copy is a copy that goes stale with nothing reddening. This
    # paragraph is a POINTER precisely so that no COVERAGE COUNT from that block is
    # restated here — if you find a count of read sites, of ladder rungs, or of scanned
    # modules, it is a regression, not a record. (The "three" above is the size of the
    # #12631 race — three rows for this key — not a coverage figure, and it is a fact
    # about a past merge that cannot go stale.)
    # The row's licence is the narrow, sufficient one: the probe's ANSWER is reused, and
    # the probe is what decides `@_docker_only`.
    "test_13557_13558_reachable_reads.py": [
        r'^monkeypatch\.setenv\("TORTOISE_DB_URI", _uri\(\)\)$'],
    # #14286 family (#14164 fallout): three modules mutated TORTOISE_DB_URI without a
    # row, so the declaration guard redded `main`. Triage for all three is
    # DELIBERATE_URI — the URI VALUE is the test's own input, not a lane the test needs
    # to reach — and each row is scoped to the LITERAL so a future, different URI in the
    # same file still reds (a shape-level `setenv` row would pre-authorize it).
    #
    #   test_13094_graphevent_home.py — the MAJORITY of its sites hand `main()` a
    #     deliberately UNREACHABLE port (`:1`) and assert the exit-2 contract on the
    #     produced refusal (each also asserts the message, several that it is "NO
    #     VERDICT"): the claim under test is that an unreadable graph yields NO VERDICT
    #     rather than a wrong one. The rest carry the bare `docker://x` literal, name no
    #     port at all and patch `module.measure` directly, so no connection is
    #     attempted. ⛔ No count is typed for either group: a numeric split here is a
    #     current-head figure with no arm behind it (an eighth site on an
    #     already-declared literal stays green), which is the rot this file's own table
    #     calls "a regression, not a record". The declaration below is what is graded —
    #     a THIRD literal reds.
    #     ⚠️ THE LITERALS BELOW ARE TWO, NOT ONE: this row was written against
    #     `docker://:@127.0.0.1:1/x` alone, and `main`'s #14183 (the walk that could not
    #     prove it reached the end) re-pointed TWO of that file's sites to `docker://x`
    #     while five kept the old literal. Declared as two literal rows rather than
    #     widened to a shape-level pattern: the LITERAL scoping is this row's whole
    #     point — a future, different URI in this file must still red.
    #   test_13337_cache_graph_declaration.py — the pair pins the record/cache
    #     disagreement: cache-without-record must SKIP (the `setenv`, whose value is
    #     the lane SIGNAL `_both_stores()` branches on) and record-without-cache must
    #     FAIL (the `delenv`). Both assertions are raised by `_both_stores()` itself,
    #     before any client is constructed.
    #   test_measure_4211_session_hierarchy.py — the URI names the TARGET the arm must
    #     refuse or refuse-to-claim: `db.example`/`hunter2` are the non-ephemeral and
    #     secret-bearing shapes N8 asserts are refused (and never echoed), and both
    #     arms here patch `tortoise.sdk.TortoiseSDK`, so no store is contacted.
    "test_13094_graphevent_home.py": [
        r'^monkeypatch\.setenv\("TORTOISE_DB_URI", "docker://:@127\.0\.0\.1:1/x"\)$',
        r'^monkeypatch\.setenv\("TORTOISE_DB_URI", "docker://x"\)$'],
    "test_13337_cache_graph_declaration.py": [
        r'^monkeypatch\.setenv\("TORTOISE_DB_URI", "docker://localhost:6379"\)$',
        r'^monkeypatch\.delenv\("TORTOISE_DB_URI", raising=False\)$'],
    "test_15525_decision_reachability.py": [
        r'^monkeypatch\.setenv\("TORTOISE_DB_URI", _base_uri\(\)\)$'],
    "test_measure_4211_session_hierarchy.py": [
        r'^monkeypatch\.setenv\("TORTOISE_DB_URI", "docker://:hunter2@db\.example:6379/tortoise"\)$',
        r'^monkeypatch\.setenv\("TORTOISE_DB_URI", "docker://:@db\.example:6379/tortoise"\)$',
        r'^monkeypatch\.setenv\("TORTOISE_DB_URI", "docker://:@127\.0\.0\.1:16379/m4211_hierarchy"\)$',
        r'^monkeypatch\.setenv\("TORTOISE_DB_URI", "docker://:@localhost:1/m4211_r10_fake"\)$'],
    # ── #14429 (for #14232) — the spool-drain rehearsal, and why none of these three
    #    spellings can reach a server ─────────────────────────────────────────────────
    # #14429 added seven mutation sites and no rows here, which redded THIS census on
    # `main` (measured at 84f0d4440f03: `test (b)`'s only failure was
    # `test_uri_env_mutations_declared.py::test_uri_env_mutations_declared`). The ten
    # sibling shards were then cancelled by the NEXT push on the PR SUPERSEDING that
    # run (`concurrency: cancel-in-progress: github.event_name == 'pull_request'`)
    # — not by fail-fast: every matrix in `python-ci.yml` sets
    # `fail-fast: false` and no `fail-fast: true`
    # exists in this repo. That supersede left the predicate at
    # `VERDICT: UNMEASURED` and `python-ci-gate` at `failure`, because a cancelled
    # shard's failure set cannot be measured. Triaged as
    # DELIBERATE_URI, per site:
    #   :389  the production-target REFUSAL probe — the assertion is `SystemExit` plus
    #         "refusing a production target", so the gate READS the value and the
    #         refusal fires before anything constructs a connection.
    #   :395  the non-vacuity arm for that same gate ("refuse everything" would pass
    #         :389 alone): the call proceeds PAST the gate and then dies on the stubbed
    #         `_mode_knobs` assertion, so again nothing connects.
    #   :568, :590, :614, :649, :676  each runs with `_stub_one_mode`, which replaces the
    #         mode's work with a stub (`test_spool_drain_rehearsal.py:529`, whose own
    #         docstring says it drives `_run`'s tail "without a graph, a server or a
    #         drain") — the URI selects a branch of the acceptance path and no server
    #         is contacted. ⛔ NOT "a throwaway graph this box serves": the URI's host
    #         and port are never dialled on these five rows.
    # Every site uses `monkeypatch`, so no lane state leaks. The literals are anchored to
    # these exact values on purpose: a FUTURE, different URI in this file must red until
    # it is triaged here, which is the whole point of the census.
    #
    # ⛔ ONE ROW, NOT TWO — `main`'s #14491 (`07a483ab38c7`) swept this same file
    # independently while this branch was open (this branch's `28a56f3d9254`), and the
    # fold AUTO-merged the two declarations into a DUPLICATE MAPPING KEY at two
    # different lines. Python silently resolves a duplicate key to the LAST one, and
    # ⛔ `--integrity` DOES grade duplicate mapping keys — `duplicate_mapping_key_issues()`
    # is composed into it FIRST (`tools/ci_selection.py:8348`), added for #5373 and
    # documented as the check to re-run after every merge, rebase or replayed commit —
    # but that walk reads the MANIFEST (`config/ci-surfaces.yml`), not a dict literal in
    # a test module. So THIS land still went uncaught: the branch's row would have been
    # shadowed with nothing red. Resolved by keeping `main`'s row: its patterns are `^…$`-ANCHORED
    # (strictly stronger scoping than this branch's unanchored ones) and this site map
    # is the fuller record.
    # ⛔ THE ARMS MUST STAY VALUE-SCOPED, NOT `setenv`-SHAPED (#14318): a
    # `docker://`-only row would leave the two gate sites unauthorised while turning
    # the gate green, and a row matching any `setenv` in this file would authorise the
    # next site nobody triaged — the #942 vacuity vector this census exists to catch.
    # `test_the_spool_rehearsal_row_covers_only_its_triaged_values` pins both
    # directions, so widening this row to a shape reds.
    "test_spool_drain_rehearsal.py": [
        r'^monkeypatch\.setenv\("TORTOISE_DB_URI", "bolt://api\.premiselabs\.co:6379/live-v5"\)$',
        r'^monkeypatch\.setenv\("TORTOISE_DB_URI", "bolt://localhost:16379/tortoise"\)$',
        r'^monkeypatch\.setenv\("TORTOISE_DB_URI", "docker://:pw@127\.0\.0\.1:6379/tortoise_test"\)$'],

    # #15700: the offline measurement's env-scrub test sets a DEAD URI
    # (`127.0.0.1:1`, constructed so nothing can dial it) INSIDE the
    # `also_restore` block, to prove that a name the RUN ITSELF installs is
    # restored rather than left pointing at a container the same run removed —
    # the #2062 poisoning, one function over. DELIBERATE_URI intent: the
    # mutation IS the subject, and the scrub under test pops it on the way out;
    # `monkeypatch`-scoped, so no lane state can leak either way. ⛔ VALUE-pinned,
    # like its neighbour above: a name-only row would authorise ANY value in this
    # file — including a live deployment's URI — so a later test targeting
    # `live-v5` would pass the census silently. The `delenv` half is a bare
    # variable name and is not a censused site at all.
    "test_15700_baseline_script.py": [
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*"docker://:pw@127\.0\.0\.1:1/dead"\)',
    ],

    # #15805 (`tests/test_cypher_diff_harness_safety.py`, landed on main while this
    # branch was open): the per-axis guard test supplies the OTHER store target
    # EXPLICITLY so a regression restoring a default from the environment is visible on
    # each axis — and `seed_graph`/`seed_record` are stubbed to `pytest.fail`, so this
    # fake `docker://` target is never dialled. DELIBERATE_URI intent: the mutation IS
    # the input that proves the harness refuses an inherited store target (`main()`
    # returns 2 before either seed runs); a real URI would defeat the assertion rather
    # than exercise anything; `monkeypatch`-scoped, so no lane state leaks. ⛔ VALUE-pinned,
    # like its neighbours: a `setenv`-shaped row would authorise ANY value in this file,
    # including a live deployment's URI (the #942 vacuity vector).
    "test_cypher_diff_harness_safety.py": [
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*"docker://:pw@127\.0\.0\.1:6379"\)',
    ],

    # #13173 Step 2: hosted + selfhost REST keyed-write tests run on isolated
    # TEMP embedded graphs (each test its own ledger/DB); `TORTOISE_DB_URI=""`
    # is the deliberate embedded-lane switch (DELIBERATE_EMBEDDED_LANE intent),
    # `monkeypatch`-scoped so no lane state leaks. VALUE-pinned to the empty
    # string so a later test in this file cannot silently set a live URI.
    "test_13173_write_idempotency_key.py": [
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*""\)',
    ],

    # #17643/#17645: the consolidation scheduler's write-free projection tests drive
    # a FAKE `FalkorProjection` (`_FakeProj`), so the URI is never dialled — it is the
    # input selecting `from_uri` over the embedded path, and the assertions read the
    # kwargs the seam passes. `delenv` intentionally forces the embedded lane
    # (DELIBERATE_EMBEDDED_LANE), the `bolt://` value exercises the URI arm against the
    # fake only (DELIBERATE_URI); both `monkeypatch`-scoped, so no lane state leaks.
    "test_17643_consolidation_scheduler.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"',
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*"bolt://user:pw@host:6379"\)',
    ],
    # #17645: same pair for the write-free graph-listing/cold-boot regression — the
    # `delenv` is the embedded cold-boot switch (DELIBERATE_EMBEDDED_LANE) and the
    # `bolt://` value is only ever handed to the fake `FalkorProjection` (DELIBERATE_URI).
    "test_17645_scheduler_blockers.py": [
        r'monkeypatch\.delenv\(\s*"TORTOISE_DB_URI"',
        r'monkeypatch\.setenv\(\s*"TORTOISE_DB_URI",\s*"bolt://user:pw@host:6379"\)',
    ],
    # DELIBERATE_EMBEDDED_LANE: keep the cache-denial graph and its journal
    # together in tmp_path while validating mixed batch writes.
    "test_17200_structural_tests_relationship.py": [
        r'^monkeypatch\.delenv\("TORTOISE_DB_URI", raising=False\)$',
    ],
    # DELIBERATE_EMBEDDED_LANE: The MCP client and both REST and MCP key checks must see
    # the default graph in their own temporary registries.
    "test_17317_asymmetric_enforcement.py": [
        r'^monkeypatch\.delenv\("TORTOISE_DB_URI", raising=False\)$',
    ],
    # DELIBERATE_EMBEDDED_LANE: The upload TestClient pairs a fake control plane with a
    # temporary upload.db.
    "test_17486_messy_files_and_transcripts.py": [
        r'^monkeypatch\.delenv\("TORTOISE_DB_URI", raising=False\)$',
    ],
    # DELIBERATE_URI: Compare the mutation clock for a URI path and an explicit graph name
    # with different host casing.
    "test_17570_update_knowledge_projection_sync.py": [
        r'^monkeypatch\.setenv\(\s*"TORTOISE_DB_URI", "redis://:pw@Example\.COM:6379/tenant_a"\)$',
        r'^monkeypatch\.setenv\(\s*"TORTOISE_DB_URI", "redis://:pw@example\.com:6379"\)$',
    ],
    # DELIBERATE_EMBEDDED_LANE: The source-quote check clears both remote endpoints while
    # running the mock extractor locally.
    "test_extractor_v4_s4_stage_claims.py": [
        r'^monkeypatch\.delenv\("TORTOISE_DB_URI", raising=False\)$',
    ],
    # DELIBERATE_EMBEDDED_LANE: `_provision_tenant` binds the SDK to a throwaway
    # record store (`TORTOISE_RECORD_DSN`) and therefore clears the graph URI, so
    # the decision-exploration assertions read the tenant's record rows instead of
    # an ambient FalkorDB graph. The delenv IS the lane switch; `monkeypatch`-scoped,
    # so no lane state leaks.
    "test_17795_decision_connections.py": [
        r'^monkeypatch\.delenv\("TORTOISE_DB_URI", raising=False\)$',
    ],
    # DELIBERATE_EMBEDDED_LANE: the registry fixture builds a throwaway embedded
    # SDK at a `tmp_path` store (`TORTOISE_DB_PATH`) for the Stripe webhook
    # conversion tests, so it clears the ambient graph URI — a redirect would
    # fold the test's org/registry rows onto a shared server graph. The delenv IS
    # the lane switch; `monkeypatch`-scoped, so no lane state leaks.
    "test_17903_conversion_tracking.py": [
        r'^monkeypatch\.delenv\("TORTOISE_DB_URI", raising=False\)$',
    ],
}

# Carve-out TEST-MODULE stems (Task 5 wires these into TEST_NO_REDIRECT_STEMS;
# a carve-out's env mutation cannot flip a lane — no redirect fires for it).
_EXEMPT_FROM_ENV_MUTATION_GUARD = frozenset() | {
    # the epic's own env-control seam unit surfaces — env control IS the input
    "test_redirect_seam.py",
    "test_wipe_server.py",
    "test_round_trip_parity.py",
    "test_loopback_predicate_single_source.py",
    # documented lifecycle carve-outs (Task 9 carve-out set)
    "test_embedded_lifecycle.py",
    "test_embedded_lifecycle_fast_close.py",
    "test_reaper.py",
    "test_reaper_orphan.py",
    "test_pre_migration_safety.py",
    "test_ops_safety.py",
    "test_migrate_db.py",
    # this task's own guard files (the uri_env fixture is the test input)
    "test_derived_names.py",
    "test_uri_env_mutations_declared.py",
    "test_markers.py",
}

# Direct environment mutations. Fixture calls are matched by syntax below.
_MUTATION_RE = re.compile(
    # `=(?!=)` — an ASSIGNMENT, never the comparison `==`. Without the
    # lookahead this arm censused reads as mutations: a test that pins the
    # value it just set (`assert os.environ["TORTOISE_DB_URI"] == "…"`)
    # was reported as an undeclared mutation site, so the only way to keep
    # it green was to declare an ASSIGNMENT pattern for the file — which
    # then authorized any future real assignment there. #11083 measured
    # both: the new H10 restore assertion (red-ed `test (g)`) and
    # `test_4503`'s declaration arm, which matched nothing but its read.
    # The restoration guard's RAW regex already spells it this way.
    r'os\.environ\["TORTOISE_DB_URI"\]\s*=(?!=)'
    r'|os\.environ\.pop\(\s*["\']TORTOISE_DB_URI["\']'
    # `setdefault` (#13177): a WRITE whenever the key is absent, which is
    # exactly the property the ambient-lane hazards key on — a test that
    # wants the embedded lane spells its unset this way and used to stay
    # invisible. Measured before this arm: `_MUTATION_RE.search(
    # 'os.environ.setdefault("TORTOISE_DB_URI", uri)')` returned None, so
    # the form was censused in NO file and no DELIBERATE_URI_MUTATIONS row
    # could ever cover it — a declaration can only match a site the census
    # produces, which is why this is a REGEX fix and not a row.
    # The `_os` alias is censused by substring, like the assignment arm; the
    # quote parity (`["\']`) matches the pop/del arms above; and the arm is
    # URI-KEY SPECIFIC like every other arm — the #12561 property (a NON-URI
    # `setenv`/`setdefault` is not a URI mutation) is pinned behaviourally in
    # `test_the_census_sees_the_setdefault_form`. Value-agnostic by design:
    # `setdefault(key, None)` is a mutation ATTEMPT and has no valid use
    # here, so it is censused rather than excused.
    # ⛔ Scope boundary, stated the way this file states the bare-`mp.` one:
    # this closes the DECLARATION census only. The restoration guard's raw
    # regex (`_RAW_URI_MUTATION_RE`, #2084) still does not flag a module-scope
    # or fixture-body `setdefault`, so the #2062 leak class is unchanged for
    # this spelling — out of scope here on purpose, because requiring a
    # save/restore PAIR for every `setdefault` changes what that guard
    # DEMANDS rather than narrowing a census (#13190).
    r'|os\.environ\.setdefault\(\s*["\']TORTOISE_DB_URI["\']'
    r'|del\s+_?os\.environ\[["\']TORTOISE_DB_URI["\']]'
)

# ── Restoration guard (#2084) ─────────────────────────────────────────────
# RAW mutations = direct os.environ writes/pops/dels. The monkeypatch
# fixture-PARAM form (monkeypatch.delenv/setenv) is NOT raw — pytest
# auto-undoes it at teardown. A RAW mutation at module scope or inside a
# fixture body has no auto-undo: it leaks into every later test in the same
# pytest process unless paired with a save-restore (the #2062 class).
# ⛔ NOT CENSUSED HERE YET: `os.environ.setdefault("TORTOISE_DB_URI", …)` is a
# raw write of this same shape and has no arm below, so a module-scope or
# fixture-body `setdefault` is outside the restoration requirement (#13190 —
# declaration census covers it since #13177; this guard's coverage is the
# open half). Stated, not implied: an unstated gap reads as coverage.
_RAW_URI_MUTATION_RE = re.compile(
    r'(?P<assign>(?:os|_os)\.environ\["TORTOISE_DB_URI"\]\s*=(?!=))'
    r'|(?P<pop>(?:os|_os)\.environ\.pop\(\s*["\']TORTOISE_DB_URI["\'])'
    r'|(?P<del>del\s+(?:os|_os)\.environ\[["\']TORTOISE_DB_URI["\']])'
)
# self-restoring inline assignment (`os.environ[...] = os.environ.get(...)`
# — reads the old value and writes it back): a restore form, not a leak.
_URI_GET_RE = re.compile(
    r'(?:os|_os)\.environ\.get\(\s*["\']TORTOISE_DB_URI["\']'
)
# bare-instance evidence: a fixture that creates pytest.MonkeyPatch() must
# call .undo() in its body (pytest does NOT auto-undo bare instances — only
# the fixture-param form).
_MONKEYPATCH_INST_RE = re.compile(
    r'\b\w+\s*=\s*pytest\.MonkeyPatch\(\)'
)
# save-restore evidence: `_old_uri = os.environ.get("TORTOISE_DB_URI")`
# captured (the value to restore) …
_URI_SAVE_RE = re.compile(
    r'([A-Za-z_]\w*)\s*=\s*(?:os|_os)\.environ\.get\(\s*["\']TORTOISE_DB_URI["\']'
)
# … and assigned back: `os.environ["TORTOISE_DB_URI"] = _old_uri`.
_URI_RESTORE_RE = re.compile(
    r'(?:os|_os)\.environ\["TORTOISE_DB_URI"\]\s*=\s*([A-Za-z_]\w*)'
)


def _exempt_stems() -> frozenset[str]:
    """Test-module STEMS exempt from the env-mutation guards.

    _EXEMPT_FROM_ENV_MUTATION_GUARD holds .py names; TEST_NO_REDIRECT_STEMS
    holds stems (the canonical carve-out registry shared with
    test_markers/test_derived_names and conftest's TORTOISE_TEST_NO_REDIRECT
    export). Normalized to stems so the DOCUMENTED carve-out exemption
    actually fires (#2084 exemption decision — see the module docstring)."""
    # The required test-isolation job has only Python's standard library.
    # Read the same literal without importing pytest and the SDK. Unpacking
    # requires exactly one definition, so a missing registry fails the job.
    tree = ast.parse((_TESTS_ROOT / "_embedded.py").read_text(encoding="utf-8"))
    (registry,) = [
        node.value
        for node in tree.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "TEST_NO_REDIRECT_STEMS"
    ]
    return frozenset(
        name.removesuffix(".py") for name in _EXEMPT_FROM_ENV_MUTATION_GUARD
    ) | frozenset(ast.literal_eval(registry))


def _exempt_paths() -> frozenset[Path]:
    """The exempt MODULES: each carve-out STEM resolved to ONE path (#9061).

    The exempt set is a list of carve-out STEMS, and a stem is not a path. Two
    wrong answers were available here, and both were live at some point:

    * matching on `path.stem` let the exemption follow the NAME into any
      directory, so a same-named module anywhere was silently outside both
      guards; and
    * assuming `tests/<stem>.py` dropped the exemption of every carve-out whose
      module does not sit at the top level — `test_smoke_embedded` is
      `tests/bench/test_smoke_embedded.py`: it is in `config/ci-surfaces.yml`'s
      carve-out set (`a carve_out file is excluded from EVERY docker leg`) and
      `tests/_embedded.py` names it as a stem precisely because "tests/bench
      rides the P2 flip via the push_extra distribution, so its URI job must
      keep the file embedded". A stem-only predicate called that file exempt;
      a top-level-only predicate called it scanned. Neither read the registry.

    So the stem is RESOLVED: the top-level module when one exists, otherwise
    the module the registry's stem names. A stem that resolves to more than one
    module is ambiguous, and `test_every_carve_out_stem_resolves_to_one_module`
    reds on it — that is what keeps a same-stem file in another directory from
    inheriting the exemption.
    """
    by_stem: dict[str, list[Path]] = {}
    for p in _iter_test_module_paths():
        by_stem.setdefault(p.stem, []).append(p)
    exempt: set[Path] = set()
    for stem in _exempt_stems():
        top = _TESTS_ROOT / f"{stem}.py"
        candidates = [top] if top.is_file() else by_stem.get(stem, [])
        if len(candidates) == 1:
            exempt.add(candidates[0])
        # 0 candidates (a dead stem) and 2+ (an ambiguous one) are BOTH red in
        # `test_every_carve_out_stem_resolves_to_one_module`. Until they are
        # fixed the exemption fails CLOSED — nothing is exempted, so an
        # ambiguity can only over-report, never silently exempt two modules.
    return frozenset(exempt)


def _is_exempt_module(path: Path) -> bool:
    """True only for the carve-out MODULE the registry names (#9061).

    By PATH, never by name: the exemption's stated rationale ("carve-out
    modules run in the URI-less lane and never co-run with docker-lane files")
    is a property of one module, so it is granted to that module and to nothing
    that merely shares its name. `_exempt_paths` resolves the registry; this is
    the single-path reading of it.
    """
    return path in _exempt_paths()


def _scanned_modules():
    """Yield (key, src) for every scanned module — the ONE scan population.

    Both guards read this, so they cannot narrow independently, and
    `test_both_guards_scan_the_recursive_population` pins the population to the
    recursive enumeration (#9061).

    The exempt set is resolved ONCE here: resolving per module would re-glob
    the tree 1076 times."""
    exempt = _exempt_paths()
    for f in _iter_test_module_paths():
        if f in exempt:
            continue
        yield _scan_key(f), f.read_text(encoding="utf-8")


def _literal_string(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        parts = (node.left, node.right)
    elif isinstance(node, ast.JoinedStr):
        parts = node.values
    elif (
        isinstance(node, ast.FormattedValue)
        and node.conversion in (-1, ord("s"))
        and node.format_spec is None
    ):
        return _literal_string(node.value)
    else:
        return None
    strings = []
    for part in parts:
        value = _literal_string(part)
        if value is None:
            return None
        strings.append(value)
    return "".join(strings)


def _positional_args(args):
    for arg in args:
        if isinstance(arg, ast.Starred) and isinstance(arg.value, (ast.Tuple, ast.List)):
            yield from _positional_args(arg.value.elts)
        else:
            yield arg


def _literal_items(node):
    if isinstance(node, ast.Dict):
        for key, value in zip(node.keys, node.values, strict=True):
            if key is None:
                yield from _literal_items(value)
            else:
                yield _literal_string(key), value


def _mutation_name(call: ast.Call, *, keyword: str = "name") -> str | None:
    first = next(_positional_args(call.args), None)
    if first is not None:
        return _literal_string(first)
    for kw in call.keywords:
        if kw.arg == keyword:
            return _literal_string(kw.value)
        if kw.arg is None:
            name = dict(_literal_items(kw.value)).get(keyword)
            if name is not None:
                return _literal_string(name)
    return None


def _without_comments(source: str) -> str:
    if "#" not in source:
        return source
    tokens = tokenize.generate_tokens(io.StringIO(source).readline)
    return tokenize.untokenize(t for t in tokens if t.type != tokenize.COMMENT).strip()


def _direct_environ_sites(src: str, node: ast.AST):
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr not in {"pop", "setdefault"}:
            return
        if _mutation_name(node, keyword="key") != "TORTOISE_DB_URI":
            return
        targets = (node.func,)
    elif isinstance(node, (ast.Assign, ast.Delete, ast.AugAssign)) or (
        isinstance(node, ast.AnnAssign) and node.value is not None
    ):
        roots = node.targets if isinstance(node, (ast.Assign, ast.Delete)) else (node.target,)
        # A tuple can contain a direct target alongside unrelated names.
        targets = (
            part
            for target in roots
            for part in ast.walk(target)
            if isinstance(part, ast.Subscript)
            and isinstance(part.ctx, (ast.Store, ast.Del))
            and _literal_string(part.slice) == "TORTOISE_DB_URI"
        )
    else:
        return

    for target in targets:
        receiver = target.value
        if not (isinstance(receiver, ast.Attribute) and receiver.attr == "environ"):
            continue
        base = receiver.value
        if not (
            (isinstance(base, ast.Name) and base.id.endswith("os"))
            or (isinstance(base, ast.Attribute) and base.attr.endswith("os"))
        ):
            continue
        # Start at the target even in a chained or tuple assignment. A call ends at
        # its own closing parenthesis, before any sibling expression.
        span = target if isinstance(node, ast.Delete) else node
        if isinstance(node, ast.Assign) and target is not node.targets[0]:
            span = ast.copy_location(ast.Expr(value=target), node)
            span.lineno, span.col_offset = target.lineno, target.col_offset
        site = ast.get_source_segment(src, span)
        assert site is not None
        site = _without_comments(site)
        if isinstance(node, ast.Delete):
            site = "del " + site
        yield target.lineno, target.col_offset, site, True


def _module_mutation_sites(key: str, src: str):
    """Collect both kinds of sites in source order, including calls on the same line."""
    sites = []
    for node in ast.walk(ast.parse(src, filename=key)):
        if isinstance(node, (ast.Assign, ast.Delete, ast.AnnAssign, ast.AugAssign, ast.Call)):
            sites.extend(_direct_environ_sites(src, node))
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"setenv", "delenv"}
        ):
            continue
        recv = node.func.value
        if not (
            (isinstance(recv, ast.Name) and recv.id.endswith("monkeypatch"))
            or (isinstance(recv, ast.Attribute) and recv.attr.endswith("monkeypatch"))
        ):
            continue
        if _mutation_name(node) == "TORTOISE_DB_URI":
            call = ast.get_source_segment(src, node)
            assert call is not None
            sites.append((node.lineno, node.col_offset, _without_comments(call), False))

    return [(key, line, site, direct) for line, _, site, direct in sorted(sites)]


def _uri_mutation_sites():
    """Yield the module, starting line and source for each mutation."""
    for key, src in _scanned_modules():
        yield from _module_mutation_sites(key, src)


def _is_declared(fname: str, line: str, *, direct_environ: bool = False) -> bool:
    """The declaration-guard matching logic (factored for pinning): a
    mutation line is declared when the file's DELIBERATE_URI_MUTATIONS
    entry exists and at least one declared regex matches the line.

    *fname* is the `tests/`-relative key (`longmem_eval/test_vector_arm.py`),
    which for a top-level module IS its bare name — so the 98 pre-#9061 bare
    entries keep working without a second lookup path. There is deliberately NO
    bare-name fallback: it was tried, and it re-opened cross-file laundering —
    `sub/test_config.py` matched the declaration written for
    `tests/test_config.py`, so a declaration for one file authorized any
    same-named file in any directory. `test_declaration_keys_are_unambiguous`
    keeps bare keys honest; `test_declaration_path_rejects_undeclared` pins that
    a same-named subdirectory module is NOT authorized."""
    declared = DELIBERATE_URI_MUTATIONS.get(fname, ())
    if not direct_environ:
        return any(re.match(p, line) for p in declared)

    line = _without_comments(line.strip())
    # The only receiver alias is _os. Never search in arguments or siblings.
    canonical = re.sub(r"^(del\s+)?_os\.", r"\1os.", line)
    return any(
        (match := re.match(p, candidate)) and "environ" in match.group()
        for candidate in {line, canonical}
        for p in declared
    )


def test_uri_env_mutations_declared():
    """Cycle-8 P1-3: every TORTOISE_DB_URI mutation in a migrated test file
    is declared in DELIBERATE_URI_MUTATIONS — an undeclared delenv/setenv on
    a docker half silently constructs embedded and passes green (the #942
    vacuity vector). A NEW mutation in a migrated file reds until triaged."""
    undeclared = []
    for fname, lineno, line, direct in _uri_mutation_sites():
        if not _is_declared(fname, line, direct_environ=direct):
            undeclared.append(f"{fname}:{lineno}: {line}")
    if undeclared:
        raise AssertionError(
            "undeclared TORTOISE_DB_URI mutation(s) — triage into "
            "DELIBERATE_URI_MUTATIONS (DELIBERATE_URI or "
            "DELIBERATE_EMBEDDED_LANE):\n" + "\n".join(undeclared)
        )


def _landing_check(tmp_path):
    """Exercise the required test-isolation job in a checkout without dependencies."""
    import os
    import shutil
    import subprocess

    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, env=env, check=True)
    script = ".ci-checks/check-test-isolation.sh"
    for rel in (script, "tests/_embedded.py", f"tests/{Path(__file__).name}"):
        target = tmp_path / rel
        target.parent.mkdir(exist_ok=True)
        shutil.copyfile(_REPO_ROOT / rel, target)

    def check():
        return subprocess.run(
            ["bash", script], cwd=tmp_path, env=env, capture_output=True, text=True
        )

    return check


def test_landing_direct_environ_declarations(tmp_path):
    check = _landing_check(tmp_path)
    audit = tmp_path / "tests/test_audit.py"
    allowed = 'monkeypatch.delenv("TORTOISE_DB_URI")'
    pop = 'os.environ.pop("TORTOISE_DB_URI", None)'
    multiline = 'os.environ.pop(\n    "TORTOISE_DB_URI", None)'
    for source in (
        f"{multiline}  # {allowed}",
        multiline,
        f"{pop}  # {allowed}",
        f"""os.environ.pop("TORTOISE_DB_URI", '{allowed}')""",
        f"{allowed}; {pop}",
        'os.environ.pop(key="TORTOISE_DB_URI", default=None)',
        'os.environ.setdefault(key="TORTOISE_DB_URI", value="other")',
        'os.environ.pop(**{"key": "TORTOISE_DB_URI", "default": None})',
        'os.environ.setdefault(**{"key": "TORTOISE_DB_URI", "value": "other"})',
        'other, os.environ["TORTOISE_DB_URI"] = values',
        'os.environ["TORTOISE_DB_URI"], a = "other", 1',
        'a, (os.environ["TORTOISE_DB_URI"], b) = 1, ("other", 2)',
        '(a, os.environ["TORTOISE_DB_URI"]) = (1, "other")',
        f'a, (b, os.environ["TORTOISE_DB_URI"]) = 1, (2, "other")  # {allowed}',
        '''os.environ['TORTOISE_DB_URI'] = "other"''',
        'os.environ["TORTOISE_DB_URI"]: str = "other"',
        'os.environ["TORTOISE_DB_URI"] += "other"',
        'ctx.local_os.environ.pop(*[f"TORTOISE_DB_URI"], None)',
        'os.environ.setdefault(*("TORTOISE_" + "DB_URI", "other"))',
    ):
        audit.write_text(source)
        rejected = check()
        assert rejected.returncode == 1, (source, rejected)
        assert "test_audit.py:1:" in rejected.stdout + rejected.stderr

    for mutation in (
        'local_os.environ.pop("TORTOISE_DB_URI", None)',
        'local_os.environ["TORTOISE_DB_URI"] = "other"',
        'local_os.environ.setdefault("TORTOISE_DB_URI", "other")',
        'del local_os.environ["TORTOISE_DB_URI"]',
    ):
        audit.write_text(f"import os as local_os\n{mutation}")
        rejected = check()
        assert rejected.returncode == 1, (mutation, rejected)
        assert "test_audit.py:2:" in rejected.stdout + rejected.stderr

    audit.write_text('os.environ["TORTOISE_DB_URI"]: str')
    (tmp_path / "tests/test_hnsw_vector_index.py").write_text(f"_{pop}")
    clean = check()
    assert clean.returncode == 0, clean.stdout + clean.stderr


def test_direct_environ_site_excludes_unrelated_source():
    pop = 'os.environ.pop(\n    "TORTOISE_DB_URI", None)'
    source = f'prefix(); {pop}; suffix()  # monkeypatch.delenv("TORTOISE_DB_URI")'
    assert _module_mutation_sites("test_audit.py", source) == [("test_audit.py", 1, pop, True)]
    annotated = 'os.environ.pop(  # ignored\n    "TORTOISE_DB_URI", "# literal")'
    [(key, _, site, direct)] = _module_mutation_sites("test_audit.py", annotated)
    assert "# ignored" not in site and "# literal" in site
    assert not _is_declared(key, annotated, direct_environ=direct)


def test_landing_rejects_monkeypatch_setenv(tmp_path):
    check = _landing_check(tmp_path)
    audit = tmp_path / "tests/test_audit.py"
    for receiver in ("self.monkeypatch", "local_monkeypatch", "self.local_monkeypatch"):
        for call in (
            f'{receiver}.setenv("TORTOISE_DB_URI", "other")',
            f"""{receiver}.setenv("TORTOISE_DB_URI", 'monkeypatch.delenv("TORTOISE_DB_URI")')""",
            f'{receiver}.setenv(  # monkeypatch.delenv("TORTOISE_DB_URI")\n'
            '    "TORTOISE_DB_URI", "other")',
        ):
            audit.write_text(call)
            rejected = check()
            assert rejected.returncode == 1, (call, rejected)
            assert "test_audit.py:1:" in rejected.stdout + rejected.stderr


def test_landing_rejects_monkeypatch_delenv(tmp_path):
    check = _landing_check(tmp_path)
    module = tmp_path / "tests/test_new.py"
    for receiver in ("self.monkeypatch", "local_monkeypatch", "self.local_monkeypatch"):
        module.write_text(f'{receiver}.delenv("TORTOISE_DB_URI")')
        rejected = check()
        assert rejected.returncode == 1, (receiver, rejected)
        assert "test_new.py:1:" in rejected.stdout + rejected.stderr


def test_landing_rejects_undeclared_uri_mutation(tmp_path):
    check = _landing_check(tmp_path)
    nested = tmp_path / "tests/nested"
    nested.mkdir()
    module = nested / "test_new.py"
    for clean_source in (
        'monkeypatch.delenv("OTHER_KEY", raising=False)',
        '# monkeypatch.delenv("TORTOISE_DB_URI")',
    ):
        module.write_text(clean_source)
        clean = check()
        assert clean.returncode == 0, clean.stdout + clean.stderr

    # A reviewed value in the same module must not authorize another.
    module.unlink()
    wrapped = 'monkeypatch.setenv(\n    "TORTOISE_DB_URI",\n    "redis://other")'
    projection = "test_17570_update_knowledge_projection_sync.py"
    embedded = """monkeypatch.setenv("TORTOISE_DB_URI", 'monkeypatch.delenv("TORTOISE_DB_URI")')"""
    for path, call in (
        (
            "test_audit.py",
            'monkeypatch.setenv(  # monkeypatch.delenv("TORTOISE_DB_URI")\n'
            '    "TORTOISE_DB_URI",\n    "redis://other")',
        ),
        ("test_audit.py", embedded),
        ("test_projection.py", embedded),
        (
            projection,
            """monkeypatch.setenv("TORTOISE_DB_URI", 'monkeypatch.setenv("TORTOISE_DB_URI", "redis://:pw@example.com:6379")')""",
        ),
        ("test_audit.py", 'monkeypatch.setenv(f"TORTOISE_DB_URI", "other")'),
        ("test_audit.py", """monkeypatch.setenv(f"{'TORTOISE_DB_URI'}", "other")"""),
        ("test_audit.py", 'monkeypatch.setenv("TORTOISE_" + "DB_URI", "other")'),
        ("test_audit.py", 'monkeypatch.setenv(*(), name="TORTOISE_DB_URI", value="other")'),
        ("test_audit.py", 'monkeypatch.setenv(*("TORTOISE_DB_URI",), value="other")'),
        ("test_audit.py", 'monkeypatch.setenv(*["TORTOISE_DB_URI", "other"])'),
        ("test_audit.py", 'monkeypatch.setenv(**{"name": "TORTOISE_DB_URI", "value": "other"})'),
        (
            "test_audit.py",
            'monkeypatch.setenv(**{**{"name": "TORTOISE_DB_URI"}, "value": "other"})',
        ),
        (projection, 'monkeypatch.setenv(\n    "TORTOISE_DB_URI", "redis://other")'),
        (projection, wrapped),
        ("test_audit.py", wrapped),
        ("nested/test_new.py", 'monkeypatch.delenv("TORTOISE_DB_URI", raising=False)'),
        ("nested/test_new.py", 'monkeypatch.setenv(name="TORTOISE_DB_URI", value="redis://other")'),
        ("nested/test_new.py", 'monkeypatch.delenv(name="TORTOISE_DB_URI")'),
        (
            "nested/test_new.py",
            'monkeypatch.setenv(  # use alternate endpoint\n    "TORTOISE_DB_URI", "redis://other")',
        ),
        ("nested/test_new.py", 'monkeypatch.delenv(("TORTOISE_DB_URI"))'),
        ("nested/test_new.py", 'monkeypatch.delenv ("TORTOISE_DB_URI")'),
        ("nested/test_new.py", 'monkeypatch.delenv("TORTOISE_" "DB_URI")'),
        ("nested/test_new.py", wrapped),
        ("nested/test_new.py", "monkeypatch.setenv(\n    'TORTOISE_DB_URI', 'redis://other')"),
        ("nested/test_new.py", "monkeypatch.delenv(\n    'TORTOISE_DB_URI')"),
    ):
        target = tmp_path / "tests" / path
        target.write_text(call)
        rejected = check()
        assert rejected.returncode == 1, (path, call, rejected)
        assert f"{path}:1:" in rejected.stdout + rejected.stderr
        target.unlink()

    # A comment between arguments must not obscure a reviewed call either.
    audit = tmp_path / "tests/test_audit.py"
    audit.write_text(
        'monkeypatch.setenv("TORTOISE_DB_URI",  # "redis://other"\n'
        '    f"docker://:{secret}@127.0.0.1:1/tortoise")'
    )
    clean = check()
    assert clean.returncode == 0, clean.stdout + clean.stderr


def test_uri_mutations_declared_files_exist():
    """The table's file keys must resolve to real test modules — a typo'd
    key silently exempts nothing (and the guard's missing-file red would be
    the only signal)."""
    scanned = {_scan_key(p) for p in _iter_test_module_paths()}
    scanned_names = {p.name for p in _iter_test_module_paths()}
    for fname in DELIBERATE_URI_MUTATIONS:
        assert fname in scanned or fname in scanned_names, \
            f"DELIBERATE_URI_MUTATIONS key {fname!r} is not a test module"


def test_the_scan_is_recursive():
    """#9061: the census must see EVERY directory, not `tests/` + `tests.e2e/`.

    Pins the enumeration itself, because the guard's only failure mode when it
    narrows is silence: 72 modules and 7 mutation sites were outside it while
    it reported green.
    """
    scanned = {_scan_key(p) for p in _iter_test_module_paths()}
    for required in ("longmem_eval/test_assembly_arm.py",
                     "longmem_eval/test_vector_arm.py",
                     "e2e/auth/test_bff_flow.py"):
        assert required in scanned, (
            f"the census scan does not reach {required!r} — the glob stopped "
            f"covering the tree (#9061)")


def test_both_guards_scan_the_recursive_population():
    """#9061: the PINS above are worthless unless the GUARDS use the population.

    `test_the_scan_is_recursive` passed even with both guards reverted to the
    pre-#9061 flat glob, because the 72 newly-visible modules hold no violation
    today — a pin with nothing to see is silent, not safe. So bind each guard's
    population to the recursive enumeration and require that neither can scan
    independently:

      * both guards yield from the SAME seam (`_scanned_modules`), and
      * that seam IS the recursive enumeration minus the carve-out modules.
    """
    exempt = _exempt_paths()
    expected = {_scan_key(p) for p in _iter_test_module_paths()
                if p not in exempt}
    restored = {name for name, _src in _non_exempt_test_files()}
    assert restored == expected, (
        "the restoration guard's population drifted from the recursive scan "
        f"— missing {sorted(expected - restored)[:5]}")
    # The declaration guard's output is SITES, not a population, so a narrowed
    # scan would not show up in its results — pin that it READS the seam
    # functionally (`test_both_guards_consume_the_one_population`).


def test_both_guards_consume_the_one_population(monkeypatch):
    """#9061: a guard that iterates its OWN glob can narrow without reddening.

    Functional, not textual: the population seam is replaced by one synthetic
    module and each guard must report on THAT module. A guard holding its own
    `glob(...)` would not see the sentinel and reds here, whatever its source
    looks like — the previous version of this pin scanned the file's own text
    for `_scanned_modules()`, which a mere annotation on the def line defeated
    (the string then matched the TEST's literal instead of the function).
    """
    sentinel = "synthetic/sub/test_planted_9061.py"
    planted = 'x = 1\nos.environ.pop("TORTOISE_DB_URI", None)\n'
    monkeypatch.setattr(sys.modules[__name__], "_scanned_modules",
                        lambda: iter([(sentinel, planted)]))
    sites = list(_uri_mutation_sites())
    files = list(_non_exempt_test_files())
    assert [s[0] for s in sites] == [sentinel], (
        "the declaration guard did not read the one scan population — it is "
        f"iterating its own glob (#9061): {sites}")
    assert [name for name, _src in files] == [sentinel], (
        "the restoration guard did not read the one scan population — it is "
        f"iterating its own glob (#9061): {files}")


def test_a_subdirectory_module_cannot_inherit_a_carve_out_exemption():
    """#9061: the exempt set is a list of STEMS; a stem is not a path.

    Matching on `path.stem` exempted ANY module whose name appeared in the
    carve-out registry, so the moment the scan went recursive a new same-named
    file in any directory was silently outside both guards. The exemption is a
    property of the module the registry NAMES, so it is granted by path — and
    the stem is RESOLVED to that module rather than assumed to be top-level
    (`test_smoke_embedded` is `tests/bench/test_smoke_embedded.py`: a predicate
    of `tests/<stem>.py` would have revoked a live carve-out exemption instead
    of fixing the inheritance).
    """
    stack = _TESTS_ROOT / "bench" / "test_smoke_embedded.py"
    assert stack.is_file(), "the module this pin reads has moved"
    assert _is_exempt_module(stack), (
        "the module the carve-out registry names by stem lost its exemption — "
        "`test_smoke_embedded` resolves to tests/bench/, not to a top-level "
        "file (#9061)")
    # …and the NAME buys nothing in another directory: a same-stem module
    # elsewhere does not inherit it (nothing resolves by name any more).
    for other in ("mini_beir", "eval/retrieval"):
        intruder = _TESTS_ROOT / other / "test_smoke_embedded.py"
        assert not _is_exempt_module(intruder), (
            f"a module in {other}/ inherited the carve-out exemption by STEM "
            "— the exemption must be granted by path (#9061)")
    assert not _is_exempt_module(stack.parent / "test_embedded_lifecycle.py"), (
        "a sibling module in the carve-out's directory must not inherit its "
        "exemption")


def test_every_carve_out_stem_resolves_to_one_module():
    """Every exempt stem must name exactly ONE module — the registry's target.

    `_exempt_paths` resolves a stem to the module the carve-out registry names,
    and that is only sound while the resolution is UNAMBIGUOUS: a stem matching
    two modules (a top-level file plus an `e2e/` twin, say) must red here
    instead of silently exempting both. A stem naming NO module is a dead entry
    — the exemption it claims is granted to nothing, which reads as registered
    coverage in `TEST_NO_REDIRECT_STEMS` while doing no work.
    """
    by_stem: dict[str, list[str]] = {}
    for p in _iter_test_module_paths():
        by_stem.setdefault(p.stem, []).append(_scan_key(p))
    exempt = _exempt_stems()
    ambiguous = {s: by_stem[s] for s in exempt if len(by_stem.get(s, [])) > 1}
    assert not ambiguous, (
        "carve-out stem(s) resolving to more than one module — the exemption "
        "would land on the wrong file: "
        + "; ".join(f"{s} -> {v}" for s, v in sorted(ambiguous.items())))
    dead = sorted(s for s in exempt if s not in by_stem)
    assert not dead, (
        f"carve-out stem(s) naming no test module: {dead} — a dead exemption "
        "looks like registered coverage and does no work")
    # …and the resolution must reach the module the stem names, not skip it.
    assert (_TESTS_ROOT / "bench" / "test_smoke_embedded.py") in _exempt_paths(), (
        "`test_smoke_embedded` resolves to tests/bench/ — the resolved exempt "
        "set must contain it (#9061)")


def test_the_15700_row_covers_only_its_triaged_value():
    """#15770: the row is VALUE-pinned, in both directions.

    ⛔ A name-only row (`monkeypatch.setenv("TORTOISE_DB_URI"`) would authorise
    ANY value in that file — including a live deployment's URI — so a later test
    there could target `live-v5` and pass the census silently, while this table
    claims to be value-scoped (the neighbouring spool row has the same pin for
    the same reason). Pinned both ways: the triaged line must match, and a live
    target (or a raw `os.environ` assignment) must not.
    """
    row = DELIBERATE_URI_MUTATIONS["test_15700_baseline_script.py"]

    def declared(line: str) -> bool:
        return any(re.search(pattern, line) for pattern in row)

    assert declared(
        'monkeypatch.setenv("TORTOISE_DB_URI", '
        '"docker://:pw@127.0.0.1:1/dead")')
    for line in (
        'monkeypatch.setenv("TORTOISE_DB_URI", '
        '"bolt://api.premiselabs.co:6379/live-v5")',
        'monkeypatch.setenv("TORTOISE_DB_URI", '
        '"bolt://localhost:16379/tortoise")',
        'os.environ["TORTOISE_DB_URI"] = "docker://:pw@127.0.0.1:1/dead"',
    ):
        assert not declared(line), line


def test_declaration_keys_are_unambiguous():
    """A bare-name key must match exactly ONE module.

    Keys are looked up by `tests/`-relative key, which for a top-level module IS
    its bare name, so the 98 pre-#9061 entries need no second lookup path. The
    hazard a bare name still carries is REASSIGNMENT: a key written for
    `tests/test_foo.py` keeps its name when that file is deleted and a
    `tests/sub/test_foo.py` appears, and nothing about the string changes.
    """
    by_name: dict[str, list[str]] = {}
    for p in _iter_test_module_paths():
        by_name.setdefault(p.name, []).append(_scan_key(p))
    ambiguous = {k: v for k, v in by_name.items() if len(v) > 1}
    offenders = sorted(k for k in DELIBERATE_URI_MUTATIONS if k in ambiguous)
    assert not offenders, (
        "bare-name declaration key(s) matching more than one module — key "
        "them by their tests/-relative path instead: "
        + "; ".join(f"{k} -> {ambiguous[k]}" for k in offenders))
    # …and a bare key must still BE the top-level module it was written for.
    # `by_name` catches a key that matches two paths TODAY; it cannot see a
    # reassignment, and a bare key whose module is gone matches NO site at all —
    # a dead declaration that reads as coverage while authorizing nothing.
    moved = sorted(k for k in DELIBERATE_URI_MUTATIONS
                   if "/" not in k and not (_TESTS_ROOT / k).is_file())
    assert not moved, (
        "bare-name declaration key(s) whose top-level module no longer exists "
        f"— dead declarations: {moved}")


def _duplicate_dict_keys(src: str) -> dict[str, list[str]]:
    """Keys repeated inside ONE dict literal in *src*, keyed by that dict's name.

    Source-level on purpose: a repeated key is not a style complaint, it is a
    SILENT shadow — Python keeps the last value and raises nothing, so two rows
    that read as two rows are one row at read time.
    """
    out: dict[str, list[str]] = {}
    for node in ast.parse(src).body:
        target = getattr(node, "target", None) or (
            node.targets[0] if isinstance(node, ast.Assign) and node.targets else None)
        value = getattr(node, "value", None)
        if not isinstance(value, ast.Dict) or target is None:
            continue
        name = getattr(target, "id", None) or getattr(target, "attr", None)
        keys = [k.value for k in value.keys
                if isinstance(k, ast.Constant) and isinstance(k.value, str)]
        seen: set[str] = set()
        dupes: list[str] = []
        for k in keys:
            if k in seen:
                dupes.append(k)
            seen.add(k)
        dupes = list(dict.fromkeys(dupes))
        if dupes and name:
            out[name] = dupes
    return out


def test_the_declaration_table_carries_no_duplicate_key():
    """A REPEATED key in a declaration dict is silent: Python keeps the last one.

    ⛔ WHY (MEASURED, this is not hypothetical). Merging `origin/main`
    `745c71c265` into PR #13124 produced exactly this state: `main`'s `#13176`
    and this branch each added a `test_13034_currency_rule_reads_position.py`
    entry, in DIFFERENT regions of `DELIBERATE_URI_MUTATIONS`, so git
    auto-merged both. The file then carried **137 keys for 136 entries**, and
    `_is_declared` silently graded the LAST one while a reader saw two rows.

    Nothing red-ed, and both halves of the reason are the point:

    * `test_declaration_keys_are_unambiguous` asks a DIFFERENT question — whether
      one key matches more than one MODULE — so a duplicate key inside one dict
      is not its business; and
    * the guard matches against the runtime `dict`, which cannot see the shadowed
      copy at all. A shadowed row is coverage that reads as present and
      authorizes nothing, i.e. the vanish-without-a-red shape this whole table
      exists to prevent.

    So the table is read as SOURCE here, not as the object it becomes.
    """
    src = Path(__file__).read_text(encoding="utf-8")
    dupes = _duplicate_dict_keys(src)
    assert not dupes, (
        "duplicate key(s) in a declaration dict — Python keeps the LAST value "
        "silently, so the earlier row authorizes nothing while still reading as "
        "coverage. Keep ONE row per file (and say in a comment why the other "
        "was dropped): "
        + "; ".join(f"{table} -> {keys}" for table, keys in dupes.items()))
    # …and the reader is non-vacuous: it must REPORT the exact shape the merge
    # shipped (three literals after the shadowed one), not merely parse cleanly.
    assert _duplicate_dict_keys('X = {"a": [], "b": [], "a": []}') == {"X": ["a"]}


def test_the_cost_skip_cannot_hide_a_uri_agnostic_leak():
    """#9061: the restoration guard's fast-path must not skip the bare-instance
    check, which does not depend on the URI string.

    The guard skips a module that mentions neither `TORTOISE_DB_URI` nor a bare
    `pytest.MonkeyPatch()`. That skip is sound by construction — a module whose
    source contains neither cannot hold a site this guard reports, and the
    second predicate IS the URI-agnostic check's trigger, so it cannot hide a
    module that check would flag. A URI-ONLY skip is still wrong: a fixture that
    sets some OTHER variable through a bare MonkeyPatch and never calls
    `.undo()` leaks exactly like the #2062 pop did, and its source contains no
    URI at all. So the fixture below is a real violation with no URI in it — if
    the skip is ever narrowed back to the URI alone, this reports nothing and
    the test reds.
    """
    src = (
        "import pytest\n"
        "\n\n"
        "@pytest.fixture\n"
        "def port_fixture():\n"
        "    mp = pytest.MonkeyPatch()\n"
        '    mp.setenv("TORTOISE_TEST_DOCKER_PORT", "1234")\n'
        "    yield\n"
    )
    assert "TORTOISE_DB_URI" not in src, "the fixture must contain no URI string"
    violations = _restoration_violations([("synthetic_no_uri.py", src)])
    assert violations, (
        "a fixture-created bare MonkeyPatch() with no .undo() must be reported "
        "even when the file contains no TORTOISE_DB_URI — the cost skip must "
        "not gate the URI-agnostic check (#9061)")
    assert "undo" in " ".join(violations), violations


# ═══════════════════════════════════════════════════════════════════════
# Restoration guard (#2084) — static scope/evidence analysis helpers
# ═══════════════════════════════════════════════════════════════════════

def _scope_map(src: str) -> list[tuple[str, str | None]]:
    """Per-line scope classification, FAIL-CLOSED by construction.

    `_scope_map_pass` carries a single-quoted literal across a backslash
    continuation, which can only be justified by the source PARSING: on an
    unparsable source an unclosed literal proves nothing, and honouring it
    attributes every remaining line to the function that opened the literal —
    HIDING violations instead of surfacing them.

    So the gate compiles the source, and when it cannot, BOTH passes run and a
    line is labelled `("top", None)` unless they AGREE. Choosing one pass and
    ARGUING it is the safe direction is what a reviewer caught here: the
    no-carry pass is the over-reporting direction only for a continuation at
    column 0 — for an INDENTED one it is the HIDING direction, because the
    continuation line's bracket stays counted and every later `def` is skipped.
    Disagreement therefore resolves to module scope, which surfaces a mutation
    rather than absorbing it.

    The gate compiles `src.lstrip(BOM)`: `compile()` rejects a UTF-8 BOM that
    the module loader strips, so a file that IS a valid module would otherwise
    lose the carry and hide on the indented shape above (measured against
    `origin/main`, which reports that mutation)."""
    try:
        # A test file may carry a deprecation-shaped escape sequence; compiling
        # it here must not print a warning the guard never printed before.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            compile(src.lstrip("\ufeff"), "<scope-map>", "exec")
    except (SyntaxError, ValueError):
        carried, _ = _scope_map_pass(src, allow_single_carry=True)
        plain, _ = _scope_map_pass(src, allow_single_carry=False)
        return [a if a == b else ("top", None) for a, b in zip(carried, plain, strict=True)]
    scopes, _ = _scope_map_pass(src, allow_single_carry=True)
    return scopes


def _scope_map_pass(
    src: str, *, allow_single_carry: bool
) -> tuple[list[tuple[str, str | None]], str | tuple[str, str] | None]:
    """One pass. ("top", None) for module-level
    code, ("fixture", <name>) inside a @pytest.fixture-decorated
    function, ("fn", <name>) inside any other function.

    Forward indentation-stack parse (layout-independent): a statement at
    indent <= a function's indent closes it, so a module-level try/finally
    probe that appears AFTER a top-level def stays classified "top" (the
    backward first-def-wins scan misclassified that shape). Continuation
    lines (open parens) and decorator stacks are handled; function-scoped
    monkeypatch fixtures are restored by pytest at teardown, the #2062
    leak class lives in the "top" and "fixture" scopes."""
    lines = src.split("\n")
    scopes: list[tuple[str, str | None]] = [("top", None)] * len(lines)
    # Continuation state comes from CODE brackets only — a bracket inside a
    # string literal or comment is copy, not an open expression (#8995).
    stack: list[tuple[int, str, str]] = []  # (indent, kind, name)
    paren = 0
    pending_fixture = False
    state: str | tuple[str, str] | None = None
    for i, line in enumerate(lines):
        # Count brackets in CODE ONLY. A bracket inside a string literal or a
        # comment is not a continuation: `assert "(as of" in text` left the
        # counter stuck at 1 for the rest of the file, so every later `def`
        # (guarded on `paren == 0`) was skipped and its body was attributed to
        # the LAST function that opened — measured on
        # `tests/test_time_aware_sdk_2520.py`, where a compliant
        # `@contextmanager` helper was reported as a mutation inside an
        # unrelated test (#8937 / #8487).
        code, state = _code_only(line, state, allow_single_carry=allow_single_carry)
        stripped = code.strip()
        if stripped.startswith("@") and paren == 0:
            # precise fixture-marker test: `.fixture(` / `.fixture\n` — a
            # bare "fixture" substring (usefixtures, parametrize ids) must
            # NOT set pending_fixture (#2084 review P2)
            if re.search(r'\.fixture\b', stripped):
                pending_fixture = True
            scopes[i] = stack[-1][1:] if stack else ("top", None)
        elif re.match(r'^(\s*)(?:async\s+)?def\s+\w+', code) and paren == 0:
            ind = len(code) - len(code.lstrip())
            while stack and stack[-1][0] >= ind:
                stack.pop()
            name = re.match(r'^(\s*)(?:async\s+)?def\s+(\w+)', code).group(2)
            stack.append((ind, "fixture" if pending_fixture else "fn", name))
            pending_fixture = False
            scopes[i] = stack[-1][1:]
        elif stripped and paren == 0 \
                and not stripped.startswith(("#", "def", "@")):
            ind = len(code) - len(code.lstrip())
            while stack and stack[-1][0] >= ind:
                stack.pop()
            if ind == 0:
                pending_fixture = False
            scopes[i] = stack[-1][1:] if stack else ("top", None)
        else:
            scopes[i] = stack[-1][1:] if stack else ("top", None)
        # Paren balance over `code`, the `_code_only` output — code brackets
        # only, so a bracket inside copy cannot freeze the continuation state
        # (#8995). NOT over the raw line (#8487), and NOT over a second,
        # `tokenize`-based counter (deleted): `tokenize` emitted ONE column for the
        # `FSTRING_MIDDLE` holding `{{`, so the second brace of `f"a {{ b"`
        # reaches a tokenize-span counter as code and opens a paren that
        # nothing closes. Measured on this tree by diffing the two scope maps
        # over the whole guard scan set — every module `_scanned_modules()`
        # scans (`_iter_test_module_paths()`, not a flat glob): 8 files / 9,263
        # mislabelled lines, every one of them a `{{` on an f-string line —
        # `tests/test_ship_test_onboarding.py` alone loses 5,845 lines from its
        # `{{` at L546. `_code_only` blanks the whole literal, f-string braces
        # included, in one column-aligned pass.
        for ch in code:
            if ch in "([{":
                paren += 1
            elif ch in ")]}":
                paren = max(0, paren - 1)
    return scopes, state


def _code_only(
    line: str,
    state: str | tuple[str, str] | None,
    *,
    allow_single_carry: bool = True,
) -> tuple[str, str | tuple[str, str] | None]:
    """The CODE part of one line: string literals and comments replaced by
    spaces, so a bracket inside them cannot unbalance a continuation count.

    COLUMN-ALIGNED: the returned text is the same length as `line`, so the
    leading-whitespace count of the code is the code's real indent.

    `state` is the carried lexer state: `None`, a triple-quote delimiter, or a
    ``('single', quote)`` pair for a single-quoted literal still open at end of
    line. That last case is a BACKSLASH CONTINUATION — the only way such a
    literal spans lines in valid code — and it carries because without it the
    continuation line reads as CODE: measured, ``q = "MATCH (n )\\`` followed
    by an INDENTED ``    (foo"`` leaves the ``(`` counted, so a later
    module-level statement is attributed to the function above it — HIDING it
    (review r11 P2). At COLUMN 0 the same shape fails the other way: the
    continuation closes the function, its body reads as module scope, and the
    guard over-reports instead. It carries ONLY when `allow_single_carry` — `_scope_map` turns it OFF for a source
    that does not compile, because there an unclosed literal proves nothing and
    a carry would swallow the tail.

    KNOWN LIMIT (pinned by `test_pep701_nested_quote_is_a_KNOWN_limitation`):
    an f-string nesting the SAME quote kind in a replacement field
    (``f"{d["a(b"]}"``) closes at the nested quote, so that field's brackets
    are read as code. 3.12 accepts the shape; no file in this tree uses it.

    Tracks a triple-quoted region across lines (docstrings are the common
    case), honouring backslash escapes on the closing delimiter exactly as
    `_toggle_triple_quotes` does. The two lexers answer different questions
    ("which columns are code" here, "is this position inside a string" there)
    and so cannot be folded into one pass — the shared escape rule is pinned
    equal by
    `test_the_two_triple_quote_lexers_agree_on_escaped_delimiters`.
    Single/double-quoted literals are consumed whole, honouring backslash
    escapes; a `#` outside a string starts a comment."""
    out: list[str] = []
    i = 0
    n = len(line)
    triple = state if isinstance(state, str) else None
    carried = state[1] if isinstance(state, tuple) else None
    if carried is not None:
        quote = carried
        while i < n:
            if line[i] == "\\":
                out.append(" " * min(2, n - i))
                i += 2
                continue
            if line[i] == quote:
                out.append(" ")
                i += 1
                carried = None
                break
            out.append(" ")
            i += 1
        if carried is not None:
            return "".join(out), ("single", quote)
    while i < n:
        if triple is not None:
            end = _find_unescaped(line, triple, i)
            if end == -1:
                out.append(" " * (n - i))
                return "".join(out), triple
            # Pad the WHOLE in-string span, closing delimiter included, so the
            # result stays column-aligned. Padding only the 3 delimiter columns
            # collapsed the string's content and shifted any code after a
            # mid-line close to the left, so a line that resumes code after
            # closing a region measured an indent of 3+ instead of its real
            # column (#8937 review r7, nit b).
            out.append(" " * (end + len(triple) - i))
            i = end + len(triple)
            triple = None
            continue
        ch = line[i]
        if ch == "#":
            out.append(" " * (n - i))
            break
        if line.startswith('"""', i) or line.startswith("'''", i):
            triple = line[i:i + 3]
            out.append("   ")
            i += 3
            continue
        if ch in "\"'":
            quote = ch
            out.append(" ")
            i += 1
            closed = False
            while i < n:
                if line[i] == "\\":
                    out.append(" " * min(2, n - i))
                    i += 2
                    continue
                if line[i] == quote:
                    out.append(" ")
                    i += 1
                    closed = True
                    break
                out.append(" ")
                i += 1
            if not closed:
                # Unterminated at end of line. In a source that COMPILES this
                # is necessarily a backslash continuation — no other unclosed
                # single-quoted literal is legal — so the parity of the trailing
                # backslashes needs no test of its own: `_scope_map` only
                # enables the carry for sources that compile (measured: adding
                # a parity test changes NONE of the scan set's scope maps,
                # because every shape it would reject is already unparsable).
                if allow_single_carry:
                    return "".join(out), ("single", quote)
                return "".join(out), triple
            continue
        out.append(ch)
        i += 1
    return "".join(out), triple


def _find_unescaped(line: str, delim: str, start: int) -> int:
    """Index of the first `delim` at/after `start` that is NOT backslash-
    escaped, or -1. Same escape rule as `_toggle_triple_quotes`: an odd number
    of immediately preceding backslashes escapes the delimiter, an even number
    does not. A bare `str.find` closed a region on an escaped delimiter, which
    made the two triple-quote lexers disagree about the same line."""
    i = start
    while True:
        found = line.find(delim, i)
        if found == -1:
            return -1
        backslashes = 0
        j = found - 1
        while j >= 0 and line[j] == "\\":
            backslashes += 1
            j -= 1
        if backslashes % 2 == 0:
            return found
        i = found + 1


def _scope_at(scopes: list, lineno: int) -> tuple[str, str | None]:
    """Look up the (kind, name) scope for a 1-based line number."""
    return scopes[lineno - 1]


def _in_triple_quoted_string(src: str, lineno: int, col: int = 0) -> bool:
    """True when the (line, col) position sits inside a triple-quoted
    string region.

    Subprocess child-code strings ("import os,time; os.environ.pop(...)")
    mutate the CHILD process env, never this pytest process — they must not
    count as raw process-level mutation sites. Delimiter-aware: the
    opposite quote appearing as CONTENT inside a region (a single-quote
    triple inside a double-quote triple) does not corrupt the state;
    column-aware so a same-line open+close is correctly treated as string
    content."""
    lines = src.split("\n")
    open_delim: str | None = None
    for i in range(lineno - 1):
        open_delim = _toggle_triple_quotes(lines[i], open_delim, None)
    open_delim = _toggle_triple_quotes(lines[lineno - 1], open_delim, col)
    return open_delim is not None


def _toggle_triple_quotes(line: str, open_delim: str | None,
                          col: int | None) -> str | None:
    """Toggle the triple-quote region state across `line` (up to `col`
    when given — exclusive). Returns the open delimiter or None.

    Single left-to-right pass: while a region is open only the matching
    delimiter closes it (the opposite quote is content — across lines AND
    within one line); from state None the first delimiter encountered
    opens a region."""
    end = col if col is not None else len(line)
    i = 0
    while i < end:
        backslashes = 0
        j = i - 1
        while j >= 0 and line[j] == "\\":
            backslashes += 1
            j -= 1
        escaped = backslashes % 2 == 1
        if open_delim is not None:
            if not escaped and line.startswith(open_delim, i):
                open_delim = None
                i += 3
                continue
            i += 1
            continue
        opened = False
        for tq in ('"""', "'''"):
            if not escaped and line.startswith(tq, i):
                open_delim = tq
                i += 3
                opened = True
                break
        if not opened:
            i += 1
    return open_delim


def _fixture_body(src: str, name: str) -> str:
    """The source text of a fixture's body (def line through the next
    same-level def/statement) — the evidence window for in-body restores.
    The break condition uses the def's OWN indent so a class-method
    fixture's window is bounded by the next method (a later method's
    restore cannot launder a class-method fixture's pop-without-restore)."""
    lines = src.split("\n")
    for i, line in enumerate(lines):
        m = re.match(r'^(\s*)(?:async\s+)?def\s+\w+', line)
        if m and re.search(r'\bdef\s+' + re.escape(name) + r'\b', line):
            def_indent = len(m.group(1))
            body = [line]
            for j in range(i + 1, len(lines)):
                nl = lines[j]
                if (nl.strip() and not nl.strip().startswith("@")
                        and len(nl) - len(nl.lstrip()) <= def_indent):
                    break
                body.append(nl)
            return "\n".join(body)
    return ""


def _restoration_violations(files) -> list[str]:
    """Return human-readable violations for RAW (non-monkeypatch)
    TORTOISE_DB_URI mutations at module scope or inside fixture bodies that
    lack a paired restoration mechanism (#2084 — the #2062 class).

    Evidence per leak-scope site:
      * top-level site  → the FILE's TOP-LEVEL code has a save-restore (a
        URI var captured via os.environ.get and assigned back outside any
        function — the module-level live-probe pattern). Function/fixture
        bodies are excluded so an unrelated in-test save-restore cannot
        launder a stray import-time leak.
      * fixture site    → the FIXTURE BODY assigns back a captured URI var
        (the capture may live in the fixture body or at module top, e.g.
        the test_hnsw_vector_index _graph fixture).
      * bare-instance   → a fixture body that instantiates
        pytest.MonkeyPatch() must call .undo() in its body (pytest auto-
        undoes only the fixture-PARAM form; a bare instance with a forgotten
        undo reproduces the #2062 leak through the post-fix mechanism).

    monkeypatch.X (fixture-param) sites are skipped entirely — pytest
    auto-undoes them at teardown. Subprocess-code strings (triple-quoted),
    comment lines, and self-restoring inline assignments are skipped — they
    never mutate this process's URI. The save/restore EVIDENCE census is
    filtered the same way (comment/docstring text cannot launder evidence).
    Static heuristic by design: catches the pop-without-restore CLASS, not
    perfect dataflow.
    """
    violations: list[str] = []
    for fname, src in files:
        # #9061: `_scope_map` (`_code_only`'s one column-aligned pass plus
        # the per-line bracket scan) is the whole cost of this guard, so it has
        # to run on the modules that can hold a violation, not on the size of
        # the tree. The skip is SOUND BY CONSTRUCTION, which is why it may
        # narrow the analysis at all: its two predicates are this guard's OWN —
        # a module whose source mentions
        # neither `TORTOISE_DB_URI` (the raw-mutation census below) nor a bare
        # `pytest.MonkeyPatch(` (the URI-agnostic bare-instance arm) cannot hold
        # a site this guard would report, so nothing it would flag is skipped.
        # Cost is the secondary argument, and on this shared box the absolute
        # is not even stable: the whole file measured 20s, 221s and 261s on
        # 2026-10-19 over the same population — fleet load, not tree size. The
        # skip is therefore justified by what it cannot hide, not by what it
        # saves. Cost scales with SITES.
        #
        # BOTH strings are required here: the bare-instance check below
        # (`pytest.MonkeyPatch()` without `.undo()`) is URI-AGNOSTIC — a fixture
        # that sets TORTOISE_TEST_DOCKER_PORT through a bare MonkeyPatch has no
        # `TORTOISE_DB_URI` in its source and still leaks if it never undoes. A
        # URI-only skip silently stopped looking at the FOUR modules that use
        # `pytest.MonkeyPatch(` AND carry no URI string today (18 capture an
        # instance across the population; the other 14 mention the URI and are
        # let in by that alone — no violation among any of them yet, which is
        # what made it a latent hole rather than a live one), which is why
        # `test_the_cost_skip_cannot_hide_a_uri_agnostic_leak` plants a URI-free
        # leak and asserts it is still reported.
        if "TORTOISE_DB_URI" not in src and not _MONKEYPATCH_INST_RE.search(src):
            continue
        lines = src.split("\n")
        scopes = _scope_map(src)
        # leak-scope raw sites: (lineno, scope_kind, scope_name)
        sites: list[tuple[int, str, str | None]] = []
        for m in _RAW_URI_MUTATION_RE.finditer(src):
            line_start = src.rfind("\n", 0, m.start()) + 1
            lineno = src.count("\n", 0, m.start()) + 1
            col = m.start() - line_start
            line = lines[lineno - 1]
            if line.lstrip().startswith("#"):
                continue  # comment — never executes
            if _in_triple_quoted_string(src, lineno, col):
                continue  # child-env code — never this process
            if m.lastgroup == "assign" and _URI_GET_RE.search(line):
                continue  # self-restoring inline assignment
            scope_kind, scope_name = _scope_at(scopes, lineno)
            if scope_kind in ("top", "fixture", "fn"):
                sites.append((lineno, scope_kind, scope_name))
        # save-restore evidence: file-wide for fixture-site captures; the
        # TOP-LEVEL-only census for top-level sites. Both censuses skip
        # comment lines and string regions (non-executable text cannot
        # count as restoration evidence).
        saved: set[str] = set()
        for m in _URI_SAVE_RE.finditer(src):
            line_start = src.rfind("\n", 0, m.start()) + 1
            lineno = src.count("\n", 0, m.start()) + 1
            col = m.start() - line_start
            line = lines[lineno - 1]
            if line.lstrip().startswith("#") \
                    or _in_triple_quoted_string(src, lineno, col):
                continue
            saved.add(m.group(1))
        top_saved: set[str] = set()
        for m in _URI_SAVE_RE.finditer(src):
            line_start = src.rfind("\n", 0, m.start()) + 1
            lineno = src.count("\n", 0, m.start()) + 1
            col = m.start() - line_start
            line = lines[lineno - 1]
            if line.lstrip().startswith("#") \
                    or _in_triple_quoted_string(src, lineno, col):
                continue
            if _scope_at(scopes, lineno)[0] == "top":
                top_saved.add(m.group(1))
        top_restored: set[str] = set()
        for m in _URI_RESTORE_RE.finditer(src):
            line_start = src.rfind("\n", 0, m.start()) + 1
            lineno = src.count("\n", 0, m.start()) + 1
            col = m.start() - line_start
            line = lines[lineno - 1]
            if line.lstrip().startswith("#") \
                    or _in_triple_quoted_string(src, lineno, col):
                continue
            if _scope_at(scopes, lineno)[0] == "top":
                top_restored.add(m.group(1))
        file_restored = top_saved & top_restored
        # Module-level autouse save/restore fixture: bounds EVERY test in the
        # file (runs setup+teardown around each test at any scope), so a raw
        # fn-scope pop inside a test body is restored before the next test —
        # the test_tortoise_client._restore_db_env pattern (#2084 review P2).
        autouse_bounded = False
        for m in re.finditer(
                r'@pytest\.fixture\([^)]*autouse\s*=\s*True[^)]*\)', src):
            # find the def name following this decorator
            after = src[m.end():]
            dm = re.match(r'\s*(?:async\s+)?def\s+(\w+)', after)
            if not dm:
                continue
            body = _fixture_body(src, dm.group(1))
            saved_in_body = {g for g in _URI_SAVE_RE.findall(body)}
            restored_in_body = {g for g in _URI_RESTORE_RE.findall(body)}
            if saved_in_body & restored_in_body:
                autouse_bounded = True
                break
        for lineno, scope_kind, scope_name in sites:
            if scope_kind == "top":
                if not file_restored:
                    violations.append(
                        f"{fname}:{lineno}: top-level raw TORTOISE_DB_URI "
                        "mutation with no TOP-LEVEL save-restore (capture "
                        "via os.environ.get + assign back outside any "
                        "function) — restore the URI (try/finally or "
                        "MonkeyPatch) or the leak poisons every later test "
                        "in the pytest process (#2062)")
            elif scope_kind == "fixture":
                body = _fixture_body(src, scope_name)
                in_body_restored = {m.group(1)
                                    for m in _URI_RESTORE_RE.finditer(body)}
                if not (saved & in_body_restored):
                    violations.append(
                        f"{fname}:{lineno}: fixture {scope_name!r} performs a "
                        "raw TORTOISE_DB_URI mutation but never restores it "
                        "in its body (no save-restore of a captured URI var) "
                        "— a module-scoped pop-without-restore silently "
                        "flips every later docker-lane test to embedded "
                        "(#2062). Save the old value and restore it in a "
                        "finally/after yield, or use monkeypatch/"
                        "pytest.MonkeyPatch + undo.")
            else:  # fn — test/helper body
                body = _fixture_body(src, scope_name)
                in_body_restored = {m.group(1)
                                    for m in _URI_RESTORE_RE.finditer(body)}
                if not (saved & in_body_restored) and not autouse_bounded:
                    violations.append(
                        f"{fname}:{lineno}: fn {scope_name!r} performs a raw "
                        "TORTOISE_DB_URI mutation with no in-body restore "
                        "and no module-level autouse save/restore fixture "
                        "bounding every test — the pop leaks into later "
                        "tests in the pytest process (#2084 review P2). "
                        "Restore in-fn (finally) or bound the module with an "
                        "autouse save/restore fixture.")
        # bare-instance check: pytest.MonkeyPatch() in a fixture body must
        # be paired with .undo() in the same body; at module top it must be
        # paired with .undo() somewhere in the file (pytest auto-undoes
        # ONLY the fixture-param form).
        for m in _MONKEYPATCH_INST_RE.finditer(src):
            line_start = src.rfind("\n", 0, m.start()) + 1
            lineno = src.count("\n", 0, m.start()) + 1
            col = m.start() - line_start
            if _in_triple_quoted_string(src, lineno, col):
                continue
            scope_kind, scope_name = _scope_at(scopes, lineno)
            if scope_kind == "fixture":
                body = _fixture_body(src, scope_name)
                if ".undo(" not in body:
                    violations.append(
                        f"{fname}:{lineno}: fixture {scope_name!r} creates "
                        "pytest.MonkeyPatch() but never calls .undo() in its "
                        "body — pytest auto-undoes ONLY the fixture-param "
                        "form; a bare instance with a forgotten undo leaks "
                        "the TORTOISE_DB_URI mutation into every later test "
                        "(#2084)")
            elif scope_kind == "top" and ".undo(" not in src:
                violations.append(
                    f"{fname}:{lineno}: top-level pytest.MonkeyPatch() "
                    "without any .undo() in the file — bare instances are "
                    "never auto-undone; the URI mutation leaks at import "
                    "(#2084)")
    return violations


def _non_exempt_test_files():
    """(name, src) for every scan-relevant test module — the same population
    as the declaration guard (`_scanned_modules`), so the two guards cannot
    narrow independently (#9061)."""
    yield from _scanned_modules()


def test_uri_mutations_restored():
    """#2084: every RAW (non-monkeypatch) TORTOISE_DB_URI mutation at module
    scope or inside a fixture body must be paired with a restoration
    mechanism. The declaration guard (above) cannot see a declared-but-
    unrestored pop — the #2062 incident class: module-scoped autouse
    fixtures popped the URI at setup AND teardown, stayed green under
    declaration, and poisoned every docker-lane test later in the same
    pytest process. This ADDITIONAL guard reds on that class; it is not a
    replacement for the declaration census."""
    violations = _restoration_violations(_non_exempt_test_files())
    assert not violations, (
        "unrestored module-scope/fixture TORTOISE_DB_URI mutation(s) — pair "
        "each with a save-restore (capture os.environ.get + assign back in "
        "a finally/after yield) or monkeypatch auto-undo:\n"
        + "\n".join(violations))


def test_a_def_inside_a_docstring_is_not_a_function_start():
    """A `def`-looking line inside a STRING is copy, not a function start.

    `_code_only` blanks string/comment spans before a line is matched, so a
    docstring body cannot open a scope. Without that blanking the line below is
    matched as a real `def`, and the scope map then contains a function that
    exists only as text — statements up to the next dedent are attributed to
    `fake` rather than to `test_first`, so any report about them names a scope
    the file does not have (the wrong-name class #8487 produced).

    Discriminating by construction: a counter that blanks only BRACKETS and
    not string literals — the pre-#8487 raw-line count — maps line 3 to
    ``("fn", "fake")``, while the `_code_only`-based map keeps it in
    ``test_first``.
    """
    src = (
        "def test_first():\n"
        "    \"\"\"Doc.\n"
        "\n"
        "    def fake():\n"
        "    \"\"\"\n"
        "    os.environ[\"TORTOISE_DB_URI\"] = 'docker://x/y'\n"
    )
    scopes = _scope_map(src)
    assert scopes[3] == ("fn", "test_first"), scopes[3]
    assert ("fn", "fake") not in scopes, scopes


def test_a_fixture_decorator_inside_a_docstring_is_not_a_fixture():
    """`@pytest.fixture` quoted in a docstring must not arm the decorator state.

    `_code_only` gates the decorator test too (`stripped.startswith("@")`), so a
    docstring that MENTIONS the decorator cannot set ``pending_fixture``. When
    it does, the NEXT real function is classified ``fixture``, and the guard's
    fixture arm then demands a ``.undo()`` from a function that is not a
    fixture — a false RED on correct code.

    Discriminating by construction: routed through the raw line, the guard
    reports ``synthetic_quoted_decorator.py:10: fixture 'helper' creates
    pytest.MonkeyPatch() but never calls .undo()``; through `_code_only` the
    file is clean.
    """
    src = (
        "def test_first():\n"
        "    \"\"\"Doc.\n"
        "\n"
        "    @pytest.fixture\n"
        "    \"\"\"\n"
        "    pass\n"
        "\n"
        "\n"
        "def helper():\n"
        "    mp = pytest.MonkeyPatch()\n"
        "    mp.setenv(\"TORTOISE_DB_URI\", 'docker://x/y')\n"
    )
    scopes = _scope_map(src)
    assert scopes[8] == ("fn", "helper"), (
        f"a quoted decorator must not reclassify the next def — got {scopes[8]}")
    assert _restoration_violations([("synthetic_quoted_decorator.py", src)]) == [], (
        "a helper preceded by a QUOTED decorator was policed as a fixture — "
        "the docstring armed pending_fixture")


def test_code_only_stays_column_aligned_after_a_mid_line_triple_close():
    """A triple-quoted region that CLOSES mid-line, with code after it, must
    not shift that code's column (#8937 review r7, nit b).

    `_code_only` padded only the 3 delimiter columns when closing, which
    collapsed the region's content: on a line that starts INSIDE a region and
    resumes code after the closing delimiter, the padding was 3 columns short
    per collapsed span, so `_scope_map` read a smaller indent than the code's
    real column — the statement could be attributed to an enclosing function
    instead of closing it. Unreachable in this tree today; pinned so it stays
    that way."""
    line = 'abc""" + 1'
    code, triple = _code_only(line, '"""')
    assert triple is None
    assert len(code) == len(line), (
        "the code-only text is not column-aligned with the line", code)
    assert len(code) - len(code.lstrip()) == line.index("+"), (
        "the resumed code was shifted left of its real column", code)


def test_the_two_triple_quote_lexers_agree_on_escaped_delimiters():
    """`_code_only` and `_toggle_triple_quotes` answer different questions and
    must not drift on the ESCAPE rule (#8937 review r7, nit a).

    A backslash-escaped delimiter does not close a region in Python, and
    `_toggle_triple_quotes` already honoured that. `_code_only` used a bare
    `str.find`, so it closed on the escaped delimiter and then treated the
    trailing `\\"\\"\\"` as a region OPENER — two answers for one line."""
    line = 'z = """a\\""" + 1"""'
    assert _toggle_triple_quotes(line, None, None) is None, (
        "the position lexer must not close on an escaped delimiter")
    code, triple = _code_only(line, None)
    assert triple is None, (
        "the code lexer closed on the ESCAPED delimiter and reopened at the "
        "real one — it disagrees with _toggle_triple_quotes", triple)
    assert len(code) == len(line)
    assert code.strip() == "z ="


def test_scope_map_reads_code_brackets_only():
    """#8995: a bracket inside a string literal is COPY, not an open
    expression — and counting it poisoned every `def` after it.

    This is the #8995 regression reproduced as a minimal source: an assert on a
    literal containing an unmatched `(` (test_time_aware_sdk_2520.py:115,
    `assert "(as of" in t`) left the scope map's continuation counter open for
    the rest of the file. Every later `def` was classified as a continuation of
    the function above it, so `_ku_sdk`'s `finally` restore landed outside
    `test_off_path_embeds_the_bare_query`'s evidence window and
    ``test_uri_mutations_restored`` reded — naming the WRONG function — on a
    mutation that is restored exactly as the guard requires. Pre-fix, the
    middle assertion below fails: `second` is reported as `first`.
    """
    src = (
        'import os\n'
        'def first():\n'
        '    assert "(unbalanced" in _text()\n'
        '\n'
        '\n'
        'def second():\n'
        '    old = os.environ.get("TORTOISE_DB_URI")\n'
        '    os.environ["TORTOISE_DB_URI"] = _uri()\n'
        '    try:\n'
        '        yield\n'
        '    finally:\n'
        '        os.environ["TORTOISE_DB_URI"] = old\n'
    )
    scopes = _scope_map(src)
    assert scopes[1] == ("fn", "first"), scopes[1]
    assert scopes[5] == ("fn", "second"), (
        "the def after a string literal holding an unmatched bracket must be "
        f"its OWN scope, not a continuation of `first` — got {scopes[5]}")
    assert _restoration_violations([("synthetic_8995.py", src)]) == [], (
        "a mutation restored in a finally must stay green even when an earlier "
        "line carries an unmatched bracket inside copy")
    # Falsifiability: the same source WITHOUT the restore must still red, so the
    # assertion above cannot pass by the guard going blind to this shape.
    unrestored = src.replace('os.environ["TORTOISE_DB_URI"] = old\n', '')
    assert _restoration_violations([("synthetic_8995.py", unrestored)]), (
        "the guard must still catch an unrestored mutation in the same shape")


def test_a_comment_cannot_open_a_string_or_freeze_the_scope_map():
    """A `#` comment is COPY for both lexers (#8937 review — the COMMENT arm
    had no pin left once the interim raw-line counter was replaced).

    Two arms, each discriminating against a DIFFERENT pre-fix shape:

    * `_code_only` truncates at `#` BEFORE it looks at quotes, so a comment
      that MENTIONS a triple quote cannot open a region. Without that branch
      the `\"\"\"` in the comment sets the triple state, every following line
      is blanked as string content, and the next real `def` is not recognised
      — so statements after it are attributed to the function above it.
    * the continuation counter runs over `_code_only`'s output, so an
      unmatched `(` in a comment cannot freeze it for the rest of the file —
      the raw-line count (#8487/#8995) does freeze it. That arm is observed on
      the `def` AFTER the comment line, never on the comment line itself:
      `_scope_map` assigns a line's scope BEFORE applying that line's bracket
      delta, so a frozen counter can only show up downstream. Pre-fix scope
      maps are identical to this one for the comment LINE, which is why the
      pin here is `scopes[5]`.
    """
    line = '    note = 1  # a """ triple quote and a ( bracket in prose'
    code, triple = _code_only(line, None)
    assert triple is None, (
        f"a triple quote inside a COMMENT opened a string region — {code!r}")
    assert "#" not in code and "(" not in code and '"""' not in code, (
        f"comment content survived into the code text — {code!r}")
    assert len(code) == len(line), (
        "blanking the comment shifted the column alignment", code)
    assert code.strip() == "note = 1", code

    src = (
        'def _helper():\n'
        '    note = 1  # a """ triple quote and a ( bracket in prose\n'
        '    return note\n'
        '\n'
        '\n'
        'def second():\n'
        '    return 2\n'
    )
    scopes = _scope_map(src)
    assert scopes[1] == ("fn", "_helper"), scopes[1]
    assert scopes[5] == ("fn", "second"), (
        "comment copy swallowed the next def — it was attributed to "
        f"`_helper` — got {scopes[5]}")


def test_scope_map_ignores_an_escaped_brace_in_an_fstring():
    """`{{` in an f-string is ONE brace of COPY, not an open bracket (#8995).

    A `tokenize`-span counter sees one column for the `FSTRING_MIDDLE` that
    holds `{{`, so the SECOND brace reaches the counter as code and opens a
    paren nothing closes: `f"a {{ b"` nets `+1`. Measured on this tree (the
    whole guard scan set — every `_scanned_modules()` module — with the two
    scope maps diffed against the tokenize-span counter), that mislabelled 8
    files / 9,263 lines from their first `{{` — and a COMPLIANT test appended
    downstream reded with two violations naming the wrong function.
    `_code_only` blanks the whole literal, escaped braces included.

    Only a NET-POSITIVE surplus is observable: `}}` nets `-1` and the clamp
    absorbs it, so a `}}` line alone cannot discriminate (a `{{`/`}}`-balanced
    line is invisible to the clamp as well). This source therefore carries the
    `{{` arm ONLY.
    """
    src = (
        'import os\n'
        'def first():\n'
        '    assert f"a {{ b" in _text()\n'
        '\n'
        '\n'
        'def second():\n'
        '    old = os.environ.get("TORTOISE_DB_URI")\n'
        '    os.environ["TORTOISE_DB_URI"] = _uri()\n'
        '    try:\n'
        '        yield\n'
        '    finally:\n'
        '        os.environ["TORTOISE_DB_URI"] = old\n'
    )
    scopes = _scope_map(src)
    assert scopes[5] == ("fn", "second"), (
        "an escaped brace in copy must not freeze the continuation counter — "
        f"got {scopes[5]}")
    assert _restoration_violations([("synthetic_8995_f.py", src)]) == [], (
        "a mutation restored in a finally must stay green when an earlier line "
        "carries `{{` inside an f-string")


def test_code_only_carries_a_backslash_continued_literal():
    """A single-quoted literal continued with a backslash spans LINES (r11 P2).

    `_code_only` is a per-line lexer, so it carries the open quote in its state
    or the continuation line reads as CODE. Measured before the carry:
    ``q = "MATCH (n )\\`` followed by an INDENTED ``    (foo"`` leaves the
    ``(`` counted and a later module-level statement attributed to the function
    above it — HIDING it, the #8995 class rebuilt inside its own fix. At column
    0 the shape over-reports instead (the continuation closes the function, so
    its body reads as module scope), which is why this pin uses the INDENTED
    form on purpose.
    """
    src = (
        'def f():\n'
        '    q = "MATCH (n )\\\n'
        '    (foo"\n'
        '    return 1\n'
        '\n'
        '\n'
        'def g():\n'
        '    pass\n'
    )
    compile(src, "<test>", "exec")  # the shape is VALID code, not a stray
    scopes = _scope_map(src)
    assert scopes[6] == ("fn", "g"), (
        "the continuation line was read as code and froze the scope map — "
        f"got {scopes[6]}")
    line = '    q = "MATCH (n )\\'
    code, state = _code_only(line, None)
    assert len(code) == len(line), code
    assert state == ("single", '"'), state


def test_an_unterminated_literal_does_not_swallow_the_rest_of_the_file():
    """A source that does not PARSE must not carry a literal across it (r11 P2).

    The carry is gated on `compile()`: in a source that parses, an unclosed
    single-quoted literal at end of line is necessarily a backslash
    continuation, but in one that does NOT parse it proves nothing — and
    honouring it attributes every later line to the function that opened the
    literal, HIDING a top-level mutation the raw count surfaces. Fail closed.

    Each shape below is a SyntaxError; in every one the module-level statement
    after it must stay `("top", None)`. Non-vacuous against the gate: with the
    carry enabled unconditionally, all five arms move to `('fn','f')`.
    """
    strays = (
        '    x = "oops\n',            # no trailing backslash
        "    x = \"oops\\\\\n",          # EVEN run: an escaped backslash, continues nothing
        '    x = "oops\\ \n',        # whitespace after the backslash
        '    x = "oops (\n',          # a bracket inside the stray literal
        '    x = "oops\\\n',         # ODD run, but the literal never closes
    )
    for stray in strays:
        src = 'def f():\n' + stray + 'import os\nos.environ.pop("TORTOISE_DB_URI")\n'
        try:
            compile(src, "<test>", "exec")
        except SyntaxError:
            pass
        else:  # pragma: no cover - the shapes are chosen to be unparsable
            raise AssertionError(f"{stray!r} parses; the arm proves nothing")
        scope = _scope_map(src)[2]
        assert scope == ("top", None), (
            f"{stray!r} carried across an unparsable source and attributed a "
            f"top-level mutation to the function above it — got {scope}")


def test_disagreeing_passes_resolve_to_module_scope():
    """A line the two passes disagree on is `("top", None)` — never a function.

    Choosing ONE pass and arguing it is the safe direction is what review caught:
    the no-carry pass over-reports for a continuation at column 0 but HIDES for
    an INDENTED one (the continuation line's bracket stays counted, every later
    `def` is skipped, and the mutation is absorbed by the function above it).
    Disagreement now resolves to module scope by construction, so the polarity is
    right on both arms instead of one.

    Measured: the source below is a VALID module once the UTF-8 BOM is stripped
    (`compile()` rejects the BOM, the loader strips it), and the pop line is
    `("top", None)` with the violation reported — as `origin/main` reports it.
    With the BOM strip removed the SAME answer holds, which is the point: the
    disagreement rule, not the strip, is what makes it fail closed.
    """
    body = (
        'import os\n'
        '\n'
        '\n'
        'def _ku_sdk():\n'
        '    old = os.environ.get("TORTOISE_DB_URI")\n'
        '    q = "MATCH (n )\\\n'
        '    (foo"\n'
        '    try:\n'
        '        yield\n'
        '    finally:\n'
        '        os.environ["TORTOISE_DB_URI"] = old\n'
        '\n'
        '\n'
        'os.environ.pop("TORTOISE_DB_URI")\n'
    )
    compile(body, "<test>", "exec")  # a valid module without the BOM
    # ARM 1 — a VALID module: the gate passes, so only the carry runs. This is
    # the BOM claim, and it holds with or without `lstrip` (belt and braces).
    for src in (body, "\ufeff" + body):
        scopes = _scope_map(src)
        assert scopes[-1] == ("top", None), (
            f"a module-level mutation was attributed to the function above it "
            f"(BOM={src.startswith(chr(0xfeff))}) — got {scopes[-1]}")
        assert _restoration_violations([("synthetic_bom.py", src)]), (
            "the mutation was not reported at all")
    # ARM 2 — the gate FIRES (a stray literal at the end), so the fallback and
    # its disagreement rule are what answer. The two passes disagree on the pop
    # line: the carried pass reads the indented continuation as copy, while the
    # no-carry pass keeps its `(` counted and swallows every later `def`. If the
    # fallback merely PREFERRED the no-carry pass, the mutation would be hidden
    # and this arm reds — which is the whole point of the rule.
    broken = body + 'x = "oops\n'
    try:
        compile(broken, "<test>", "exec")
    except SyntaxError:
        pass
    else:  # pragma: no cover - the arm must actually reach the gate
        raise AssertionError("the stray literal did not make the source unparsable")
    scopes = _scope_map(broken)
    assert scopes[-2] == ("top", None), (
        "with the gate firing, a disagreeing line must resolve to MODULE scope "
        f"— got {scopes[-2]}")
    assert _restoration_violations([("synthetic_broken.py", broken)]), (
        "the mutation went unreported once the gate fired")


def test_pep701_nested_quote_is_a_KNOWN_limitation():
    """PEP-701 nesting is NOT handled, and this pin says so out loud (r11 P2).

    3.12 accepts ``f"{d["a(b"]}"`` and the compiler reads it, but `_code_only`
    closes the literal at the NESTED quote, so that replacement field's
    brackets are counted as code and everything after the line is attributed to
    the scope above it. Documented in `_code_only`'s docstring; no file in this
    tree uses the shape today.

    If this test FAILS, the lexer gained nesting awareness: delete this pin and
    the docstring's KNOWN LIMIT paragraph, and assert the correct scope here.
    """
    src = (
        'def f():\n'
        '    d = {"a(b": 1}\n'
        '    x = f"{d["a(b"]}"\n'
        '\n'
        '\n'
        'def g():\n'
        '    pass\n'
    )
    compile(src, "<test>", "exec")  # PEP-701 is valid 3.12
    scopes = _scope_map(src)
    assert scopes[6] == ("fn", "f"), (
        "the PEP-701 shape is now handled — see this test's docstring")
    code, _ = _code_only('    x = f"{d["a(b"]}"', None)
    assert "(" in code, (
        "the nested quote no longer leaks the bracket — update the docstring")


def test_module_scoped_pop_without_restore_reds():
    """#2084 negative: the pre-#2073 test_index_restore pattern — a
    module-scoped autouse fixture that pops TORTOISE_DB_URI at setup and
    never restores — MUST red under the restoration guard. This is the
    exact class that caused 15 deterministic CI failures on 2026-09-01.
    Also pins the mirror-image forms: a fixture that SETS the URI and never
    restores, a del-form, and a module-top pop with no top-level
    save-restore (all leak into later tests in the same pytest process)."""
    pop_without_restore = (
        'import os\n'
        'import pytest\n'
        '\n'
        '@pytest.fixture(scope="module", autouse=True)\n'
        'def _embedded_local_file_lane():\n'
        '    os.environ.pop("TORTOISE_DB_URI", None)\n'
        '    os.environ.pop("TORTOISE_TEST_EXPECT_URI", None)\n'
        '    yield\n'
        '    os.environ.pop("TORTOISE_DB_URI", None)\n'
        '    os.environ.pop("TORTOISE_TEST_EXPECT_URI", None)\n'
    )
    set_without_restore = (
        'import os\n'
        'import pytest\n'
        '\n'
        '@pytest.fixture(scope="module", autouse=True)\n'
        'def _docker_lane():\n'
        '    os.environ["TORTOISE_DB_URI"] = _working_uri\n'
        '    yield\n'
    )
    del_without_restore = (
        'import os\n'
        'import pytest\n'
        '\n'
        '@pytest.fixture(scope="module", autouse=True)\n'
        'def _embedded_local_file_lane():\n'
        '    del os.environ["TORTOISE_DB_URI"]\n'
        '    yield\n'
    )
    top_level_pop = (
        'import os\n'
        'os.environ.pop("TORTOISE_DB_URI", None)\n'
    )
    os_alias_pop = (
        'import os as _os\n'
        'import pytest\n'
        '\n'
        '@pytest.fixture(scope="module", autouse=True)\n'
        'def _embedded_local_file_lane():\n'
        '    _os.environ.pop("TORTOISE_DB_URI", None)\n'
        '    yield\n'
    )
    laundered_top_pop = (
        'import os\n'
        'os.environ.pop("TORTOISE_DB_URI", None)\n'
        'def test_launder():\n'
        '    _old = os.environ.get("TORTOISE_DB_URI")\n'
        '    os.environ["TORTOISE_DB_URI"] = _old\n'
    )
    laundered_class_fixture = (
        'import os\n'
        'import pytest\n'
        '_old_uri = os.environ.get("TORTOISE_DB_URI")\n'
        'class TestX:\n'
        '    @pytest.fixture(autouse=True)\n'
        '    def _lane(self):\n'
        '        os.environ.pop("TORTOISE_DB_URI", None)\n'
        '        yield\n'
        '    def test_launder(self):\n'
        '        os.environ["TORTOISE_DB_URI"] = _old_uri\n'
    )
    nested_delimiter_line = (
        'import os\n'
        '_SNIPPET = """has \'\'\' inside"""\n'
        'os.environ.pop("TORTOISE_DB_URI", None)\n'
    )
    top_level_mp_without_undo = (
        'import pytest\n'
        'mp = pytest.MonkeyPatch()\n'
        'mp.delenv("TORTOISE_DB_URI", raising=False)\n'
    )
    # #2084 review P2: an async fixture with a pop-without-restore must red
    # (pre-fix the scope parser missed `async def` → body classified "top"
    # and could be laundered green by an unrelated module-level probe).
    async_fixture_pop_no_restore = (
        'import os\n'
        'import pytest\n'
        '_old_uri = os.environ.get("TORTOISE_DB_URI")\n'
        '@pytest.fixture(scope="module", autouse=True)\n'
        'async def _embedded_local_file_lane():\n'
        '    os.environ.pop("TORTOISE_DB_URI", None)\n'
        '    yield\n'
    )
    # #2084 review P2: a raw pop inside a TEST BODY with no in-fn restore
    # and no module-level autouse save/restore fixture must red (the #2062
    # leak mechanism one scope level down).
    fn_scope_pop_no_restore = (
        'import os\n'
        'def test_leak():\n'
        '    os.environ.pop("TORTOISE_DB_URI", None)\n'
    )
    # fn-scope pop in a module with an autouse save/restore fixture bounding
    # every test is SAFE (the test_tortoise_client pattern) — must stay green.
    fn_scope_pop_autouse_bounded = (
        'import os\n'
        'import pytest\n'
        '@pytest.fixture(autouse=True)\n'
        'def _restore_db_env():\n'
        '    saved_uri = os.environ.get("TORTOISE_DB_URI")\n'
        '    yield\n'
        '    if saved_uri is None:\n'
        '        os.environ.pop("TORTOISE_DB_URI", None)\n'
        '    else:\n'
        '        os.environ["TORTOISE_DB_URI"] = saved_uri\n'
        'def test_leak():\n'
        '    os.environ.pop("TORTOISE_DB_URI", None)\n'
    )
    for label, src in (
            ("pop-without-restore", pop_without_restore),
            ("set-without-restore", set_without_restore),
            ("del-without-restore", del_without_restore),
            ("top-level pop no save-restore", top_level_pop),
            ("os-alias pop (test_hnsw pattern)", os_alias_pop),
            ("top pop laundered by in-test save-restore", laundered_top_pop),
            ("class-method fixture laundered by later method",
             laundered_class_fixture),
            ("top pop after same-line nested-delimiter string",
             nested_delimiter_line),
            ("top-level MonkeyPatch without undo",
             top_level_mp_without_undo),
            ("async fixture pop-without-restore (P2)",
             async_fixture_pop_no_restore),
            ("fn-scope pop without restore (P2)",
             fn_scope_pop_no_restore)):
        violations = _restoration_violations(
            [("test_index_restore.py", src)])
        assert violations, (
            f"{label} must be flagged by the restoration guard — the "
            "#2062 class slipped through")
    # the autouse-bounded fn-scope pop must NOT red (test_tortoise_client
    # pattern — the module-level fixture restores around every test)
    bounded_violations = _restoration_violations(
        [("test_tortoise_client.py", fn_scope_pop_autouse_bounded)])
    assert not bounded_violations, (
        "fn-scope pop bounded by a module-level autouse save/restore "
        "fixture must stay green (#2084 review P2): "
        + "; ".join(bounded_violations))


def test_bare_monkeypatch_without_undo_reds():
    """#2084 negative: pytest auto-undoes ONLY the fixture-param form — a
    fixture that instantiates pytest.MonkeyPatch() and forgets .undo()
    leaks the mutation just like the #2062 raw pop. The restoration guard
    must red on the bare instance without an in-body undo (the #2073 fixed
    pattern stays green only when mp.undo() is present)."""
    mp_without_undo = (
        'import pytest\n'
        '\n'
        '@pytest.fixture(scope="module", autouse=True)\n'
        'def _embedded_local_file_lane():\n'
        '    mp = pytest.MonkeyPatch()\n'
        '    mp.delenv("TORTOISE_DB_URI", raising=False)\n'
        '    yield\n'
    )
    violations = _restoration_violations(
        [("test_index_restore.py", mp_without_undo)])
    assert violations, (
        "pytest.MonkeyPatch() without .undo() must be flagged — the "
        "forgotten-undo variant of the #2062 class")


def test_restoration_patterns_green():
    """#2084 positive: the restoration forms that count as restored stay
    green — (a) pytest.MonkeyPatch auto-undo with .undo() (the #2073 fixed
    pattern), (b) module-level live-probe try/finally save-restore,
    (c) a fixture with module-top capture + in-body restore, and the
    non-leaks that must never flag: subprocess child-code strings
    (multi-line and single-line), `==` comparison asserts, comment lines,
    self-restoring inline assignments, and newline-spanning multiline
    mutations that are properly restored."""
    monkeypatch_fixture = (
        'import pytest\n'
        '\n'
        '@pytest.fixture(scope="module", autouse=True)\n'
        'def _embedded_local_file_lane():\n'
        '    mp = pytest.MonkeyPatch()\n'
        '    mp.delenv("TORTOISE_DB_URI", raising=False)\n'
        '    yield\n'
        '    mp.undo()\n'
    )
    probe_save_restore = (
        'import os\n'
        '_OLD_URI = os.environ.get("TORTOISE_DB_URI")\n'
        'try:\n'
        '    os.environ["TORTOISE_DB_URI"] = _DB_URI\n'
        'finally:\n'
        '    if _OLD_URI is not None:\n'
        '        os.environ["TORTOISE_DB_URI"] = _OLD_URI\n'
        '    else:\n'
        '        os.environ.pop("TORTOISE_DB_URI", None)\n'
    )
    top_capture_in_body_restore = (
        'import os\n'
        'import pytest\n'
        '_old_uri = os.environ.get("TORTOISE_DB_URI")\n'
        '\n'
        '@pytest.fixture(autouse=True)\n'
        'def _graph():\n'
        '    os.environ["TORTOISE_DB_URI"] = _working_uri\n'
        '    yield\n'
        '    if _old_uri is None:\n'
        '        os.environ.pop("TORTOISE_DB_URI", None)\n'
        '    else:\n'
        '        os.environ["TORTOISE_DB_URI"] = _old_uri\n'
    )
    subprocess_string_multiline = (
        'import os\n'
        'def _spawn():\n'
        '    code = f"""\n'
        'import os, time\n'
        'os.environ.pop("TORTOISE_DB_URI", None)\n'
        '"""\n'
        '    subprocess.Popen([sys.executable, "-c", code])\n'
    )
    subprocess_string_singleline = (
        'import os\n'
        'def _spawn():\n'
        '    code = """os.environ.pop(\'TORTOISE_DB_URI\', None)"""\n'
        '    subprocess.Popen([sys.executable, "-c", code])\n'
    )
    equality_assert = (
        'import os\n'
        'assert os.environ["TORTOISE_DB_URI"] == "docker://x/y"\n'
    )
    comment_line = (
        'import os\n'
        '# os.environ.pop("TORTOISE_DB_URI", None)\n'
    )
    inline_self_restore = (
        'import os\n'
        'os.environ["TORTOISE_DB_URI"] = os.environ.get("TORTOISE_DB_URI") or ""\n'
    )
    multiline_save_restore = (
        'import os\n'
        '_old_uri = os.environ.get("TORTOISE_DB_URI")\n'
        'try:\n'
        '    os.environ["TORTOISE_DB_URI"] = \n'
        '        "docker://:pw@localhost:6379/g"\n'
        'finally:\n'
        '    os.environ["TORTOISE_DB_URI"] = \n'
        '        _old_uri\n'
    )
    probe_after_def = (
        'import os\n'
        'def _helper():\n'
        '    return 1\n'
        '_OLD_URI = os.environ.get("TORTOISE_DB_URI")\n'
        'try:\n'
        '    os.environ["TORTOISE_DB_URI"] = _DB_URI\n'
        'finally:\n'
        '    if _OLD_URI is not None:\n'
        '        os.environ["TORTOISE_DB_URI"] = _OLD_URI\n'
        '    else:\n'
        '        os.environ.pop("TORTOISE_DB_URI", None)\n'
    )
    os_alias_restore = (
        'import os as _os\n'
        '_old_uri = _os.environ.get("TORTOISE_DB_URI")\n'
        'try:\n'
        '    _os.environ["TORTOISE_DB_URI"] = _uri\n'
        'finally:\n'
        '    if _old_uri is None:\n'
        '        _os.environ.pop("TORTOISE_DB_URI", None)\n'
        '    else:\n'
        '        _os.environ["TORTOISE_DB_URI"] = _old_uri\n'
    )
    mixed_delimiter_string = (
        'import os\n'
        'def _spawn():\n'
        '    code = f"""\n'
        'note with \'\'\' quotes\n'
        'os.environ.pop("TORTOISE_DB_URI", None)\n'
        '"""\n'
        '    subprocess.Popen([sys.executable, "-c", code])\n'
    )
    for label, src in (
            ("MonkeyPatch auto-undo", monkeypatch_fixture),
            ("module probe save-restore", probe_save_restore),
            ("top capture + in-body restore", top_capture_in_body_restore),
            ("subprocess child-code string (multiline)",
             subprocess_string_multiline),
            ("subprocess child-code string (single-line)",
             subprocess_string_singleline),
            ("equality assert", equality_assert),
            ("comment line", comment_line),
            ("self-restoring inline assignment", inline_self_restore),
            ("multiline save-restore", multiline_save_restore),
            ("probe after a top-level def", probe_after_def),
            ("os-alias save-restore (test_hnsw pattern)",
             os_alias_restore),
            ("mixed-delimiter child-code string",
             mixed_delimiter_string)):
        violations = _restoration_violations([("smoke.py", src)])
        assert not violations, f"{label} must stay green: {violations}"


def test_the_census_regex_carries_no_end_of_input_anchor():
    r"""#12561: `_MUTATION_RE` is applied to WHOLE MODULE SOURCE, so an
    end-of-line anchor in an arm can only mean end-of-STRING (inert) or —
    with `re.MULTILINE` — end-of-ANY-line (no URI specificity). Neither is
    coverage, so the regex carries no end anchor, in any of Python's
    spellings: `$`, `\Z` and (3.14+) `\z`.

    Why a structural pin: an INERT arm cannot be caught behaviourally. The
    arm this test was written against (`monkeypatch\.setenv\(\s*$`) matched
    0 of the 1356 scanned modules, so every behavioural assertion about
    real forms kept passing while it sat there reading as the arm that
    catches a wrapped `setenv(` — and the test that claimed to pin "the
    multiline continuation form" passed *through* it, on a truncated string
    (`'monkeypatch.setenv('`) that has no continuation at all.

    Pinning the SPELLING is not enough — `$` alone left `\Z` free to
    re-introduce the same inert arm (verified: an appended
    `monkeypatch\.setenv\(\s*\Z` alternative passes a `"$" not in pattern`
    check). This asserts on every end-anchor spelling Python's `re` accepts.
    Residual, stated rather than chased: an exotic zero-width construction
    (`(?!\S*[\s\S])` and friends) can express end-of-input without any of
    them; enumerating arbitrary regex constructions is not a gate this file
    should own.

    DELIBERATE_URI_MUTATIONS patterns are a DIFFERENT string: `_is_declared`
    matches them against the complete monkeypatch call or the stripped
    source of a direct environment mutation. `$` marks the end of that site.
    Several use `\s*$` and are correct — this pin is
    scoped to the census regex for exactly that reason.
    """
    pattern = _MUTATION_RE.pattern
    anchors = sorted(a for a in ("$", "\\Z", "\\z") if a in pattern)
    assert not anchors, (
        "_MUTATION_RE is matched against whole module source, where an "
        f"end anchor {anchors} means end-of-STRING (inert: it can only "
        "fire on a file whose tail is the fragment) or, with re.MULTILINE, "
        "end-of-any-line with NO URI specificity (measured: 21 matches, 10 "
        "of them non-URI setenv calls — false mutations; nine red, and the "
        "tenth silently censused through an existing declaration). Keep "
        "`$` for DELIBERATE_URI_MUTATIONS patterns, which are matched per "
        "mutation site. (#12561)"
    )


def test_declaration_regex_census_surface():
    """#2084: each supported form must produce exactly one complete site."""
    forms = [
        'os.environ.pop("TORTOISE_DB_URI", None)',
        'monkeypatch.delenv("TORTOISE_DB_URI", raising=False)',
        'monkeypatch.setenv("TORTOISE_DB_URI", uri)',
        'monkeypatch.setenv(\n    "TORTOISE_DB_URI",\n    uri,\n)',
        'os.environ["TORTOISE_DB_URI"] = _uri',
        'del os.environ["TORTOISE_DB_URI"]',
        'del _os.environ["TORTOISE_DB_URI"]',
        '_os.environ["TORTOISE_DB_URI"] = _uri',
    ]
    for form in forms:
        direct = not form.startswith("monkeypatch")
        assert _module_mutation_sites("test_new.py", form) == [("test_new.py", 1, form, direct)]
    # …and it must NOT census a READ. `os.environ[...] == value` is a
    # comparison, not an assignment: before the `(?!=)` lookahead the
    # assignment arm matched its first `=`, so every test that pins the URI
    # it just planted was reported as an undeclared MUTATION site and the
    # only green fix was to declare an assignment pattern for the file —
    # which then authorized a real assignment anywhere in it. Negative
    # case, so a future widening of the arm reds HERE and not on CI
    # (#11083: the H10 restore assertion red-ed the required `test (g)`
    # shard on correct code).
    for read_form in (
        'assert os.environ["TORTOISE_DB_URI"] == "docker://h:6379/g",',
        'assert os.environ["TORTOISE_DB_URI"] == \\',
        'if os.environ["TORTOISE_DB_URI"] == uri:',
    ):
        assert not _MUTATION_RE.search(read_form), (
            f"_MUTATION_RE must not census the READ form {read_form!r} — a "
            "comparison is not a mutation (a declaration for it would "
            "authorize a real assignment in the same file)"
        )
    for non_uri in (
        'monkeypatch.setenv(\n    "TORTOISE_BACKUP_KEY",\n    key,\n)',
        'monkeypatch.setenv(\n    "BILLING_SUCCESS_URL",\n    url,\n)',
    ):
        assert not _module_mutation_sites("test_new.py", non_uri)
    # An incomplete call must fail the scan rather than silently skip a module.
    import pytest

    with pytest.raises(SyntaxError):
        _module_mutation_sites("test_new.py", "monkeypatch.setenv(")
    # the assignment arm must still catch the assignment it is for, including
    # the augmented-looking neighbourhood (`_os` alias, keyword value).
    for assign_form in (
        'os.environ["TORTOISE_DB_URI"] = "docker://h:6379/g"',
        'os.environ["TORTOISE_DB_URI"]=uri',
    ):
        assert _MUTATION_RE.search(assign_form), (
            f"_MUTATION_RE must census the ASSIGNMENT form {assign_form!r}"
        )
    # and the restoration guard's RAW regex must NOT match the monkeypatch
    # fixture-param forms (auto-undoed by pytest, not raw leaks).
    for form in (
        'monkeypatch.delenv("TORTOISE_DB_URI")',
        'monkeypatch.setenv("TORTOISE_DB_URI", uri)',
    ):
        assert not _RAW_URI_MUTATION_RE.search(form), (
            f"_RAW_URI_MUTATION_RE must not flag the auto-undo form {form!r}"
        )
    # Documented boundary (#2084 review P2): bare-instance call forms
    # (mp.delenv/mp.setenv — the #2073 fixed pattern in test_index_restore/
    # test_index_cli/test_export_cli/test_import_endpoint) are NOT censused
    # by the declaration regex; they are covered by the restoration guard's
    # undo requirement instead. Pin the boundary so a future widening does
    # not silently red those files, and a new mp.-form file is understood
    # to be censused by the restoration guard only.
    for form in (
        'mp.delenv("TORTOISE_DB_URI", raising=False)',
        'mp.setenv("TORTOISE_DB_URI", uri)',
    ):
        assert not _module_mutation_sites("test_new.py", form)


def test_the_census_sees_the_setdefault_form():
    r"""#13177: `os.environ.setdefault("TORTOISE_DB_URI", <uri>)` is a URI
    WRITE (it assigns when the key is absent) and was censused by NO arm, in
    ANY file — a fail-open hole in a guard whose contract is "every mutation
    spelling is classified". Measured on the pre-fix regex:

        _MUTATION_RE.search('os.environ.setdefault("TORTOISE_DB_URI", u)')
        -> None

    so a test could plant the URI this way and no DELIBERATE_URI_MUTATIONS
    row could cover it (a declaration matches only the lines the census
    yields), which is what makes the hole fail OPEN rather than over-report.

    ⛔ Zero-sites caveat, measured rather than assumed: at the arm's landing
    the census surfaces **0** new sites (602 before and after). FOUR code
    spellings of the form exist in the tree and NONE is in the scan
    population: `tests/eval/retrieval/run.py:902` and
    `tests/eval/retrieval/task0_probe.py:59` are eval RUNNERS, and
    `_iter_test_module_paths()` enumerates `tests/**/test_*.py` only; while
    `tortoise/__main__.py:1950` and `tools/longmem_eval/run.py:307` sit
    outside `tests/` altogether — the separate census #2857 already records
    at the `_URI_ENV` boundary note below. So the population, not this arm,
    is why those four were invisible; the arm is what makes a FUTURE
    `test_*.py` site visible. A pin here is therefore the only thing that can
    keep the arm: a behavioural assertion cannot, because no scanned module
    spells the form today.

    ⛔ Half-fix boundary, stated rather than implied: this pins the
    DECLARATION census. The restoration guard's raw regex
    (`_RAW_URI_MUTATION_RE`, #2084) still does not flag a module-scope or
    fixture-body `setdefault` — the #2062 leak class is unchanged for this
    spelling, tracked separately (#13190) because closing it changes what
    that guard DEMANDS (a save/restore pair) rather than narrowing a census.

    Same shape as `test_declaration_regex_census_surface` (negative cases
    included), so removing the arm reds HERE instead of silently reopening
    the hole.
    """
    positives = (
        'os.environ.setdefault("TORTOISE_DB_URI", db_arg)',
        "os.environ.setdefault('TORTOISE_DB_URI', db_arg)",
        'os.environ.setdefault( "TORTOISE_DB_URI", db_arg)',
        # the `_os` alias — censused by substring, like the assignment arm
        '_os.environ.setdefault("TORTOISE_DB_URI", db_arg)',
        # a wrapped call: `\s*` crosses newlines (the #12561 lesson)
        'os.environ.setdefault(\n    "TORTOISE_DB_URI",\n    db_arg,\n)',
        # no valid use, still a mutation attempt — censused, not excused
        'os.environ.setdefault("TORTOISE_DB_URI", None)',
    )
    for form in positives:
        assert _MUTATION_RE.search(form), (
            f"_MUTATION_RE must census the setdefault form {form!r} — it "
            "writes the URI when the key is absent (#13177)")
    # …and the arm is URI-KEY SPECIFIC (#12561). `os.environ.setdefault` on
    # any other name is not a URI mutation, and censusing it would red every
    # conftest-shaped module in the tree for a line that never touches the
    # URI — the over-report direction that gets an arm deleted rather than
    # narrowed.
    for non_uri in (
            'os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")',
            'os.environ.setdefault("RATE_LIMIT_DISABLED", "1")',
            'os.environ.setdefault("TORTOISE_TEST_CARVE_OUT", "1")',
            # a bare-instance / non-environ `setdefault` is not this census's
            'settings.setdefault("TORTOISE_DB_URI", uri)'):
        assert not _MUTATION_RE.search(non_uri), (
            f"_MUTATION_RE must not census the non-URI setdefault form "
            f"{non_uri!r} — the census is URI-specific (#12561)")
    # a READ of the URI is still not a mutation, in the setdefault-neighbour
    # spelling too (the #11083 class: a read counted as a mutation forced a
    # blanket file declaration to stay green).
    for read_form in (
            'assert os.environ.get("TORTOISE_DB_URI") == db_arg',
            'if "TORTOISE_DB_URI" in os.environ:',
    ):
        assert not _MUTATION_RE.search(read_form), (
            f"_MUTATION_RE must not census the READ form {read_form!r}")


def test_declaration_path_rejects_undeclared():
    """#2084 review pin (requirement 5 — declaration check intact): the
    declaration matching logic must still reject an undeclared mutation
    (no allowlist entry / no matching declared regex) and accept the
    allowlisted files. Factored via _is_declared so the path is pinned
    without mutating the real repo census."""
    assert not _is_declared(
        "test_unknown.py", 'os.environ.pop("TORTOISE_DB_URI", None)')
    assert not _is_declared(
        "test_unknown.py", 'os.environ["TORTOISE_DB_URI"] = _uri')
    # allowlisted patterns still match their file's mutation lines
    assert _is_declared("test_ep_mitigation.py", 'os.environ.pop("TORTOISE_DB_URI", None)')
    assert _is_declared("test_hosted_api.py", 'monkeypatch.delenv("TORTOISE_DB_URI")')
    # #10962: the registry-probe tests' INLINE setenv form is declared too.
    # The pre-fix declaration required the value on the next line (`,\s*$`),
    # so the inline sites were undeclared and red-ed the
    # required test shard on correct code.
    for inline in ('monkeypatch.setenv("TORTOISE_DB_URI", uri_a)',
                   'monkeypatch.setenv("TORTOISE_DB_URI", stable)',
                   'monkeypatch.setenv("TORTOISE_DB_URI", "docker://:pw@localhost:6379/spin-0")'):
        assert _is_declared("test_hosted_api.py", inline), (
            f"the inline-value setenv form {inline!r} must be declared for "
            "test_hosted_api.py (#10962) — it is the same deliberate URI "
            "branch #4661 declares, differing only in line wrapping")
    # …and the inline arm is NOT a blanket license. ⛔ The negative below is
    # taken against the SAME declared file ON PURPOSE: `test_unknown.py` is
    # absent from DELIBERATE_URI_MUTATIONS, so `_is_declared` answers False for
    # it against ANY pattern at all and such a negative pins nothing about this
    # arm's breadth (that file-scoping is already pinned at the top of this
    # test). Scoped to `test_hosted_api.py`, the assert fails the moment the
    # arm is loosened from `setenv\(\s*"TORTOISE_DB_URI",` to a bare
    # `setenv\(` — which is exactly the widening the inline shape must never
    # become.
    assert not _is_declared(
        "test_hosted_api.py", 'monkeypatch.setenv("TORTOISE_OTHER_URI", uri_a)')
    assert _is_declared(
        "test_directional_impl.py", 'os.environ["TORTOISE_DB_URI"] = _uri')
    # #9061: a declaration is bound to ONE module. Before the bare-name lookup
    # fallback was removed, a same-named module in a subdirectory inherited its
    # top-level twin's declaration — a declaration written for one file
    # authorizing another, which is the census's own failure class one level up.
    assert not _is_declared(
        "sub/test_config.py", 'monkeypatch.delenv("TORTOISE_DB_URI")')
    assert not _is_declared(
        "e2e/test_config.py", 'monkeypatch.delenv("TORTOISE_DB_URI")')
    # #12521: the `test_10015_organisation_account.py` row's arm is pinned to the
    # literal both real sites spell (`,\s*raising=False`), and that narrowing is a
    # CLAIM the row's own comment makes — so it is enforced here, not just written.
    # Scoped to the SAME declared file on purpose (the `test_unknown.py` lesson
    # above): a negative taken against an undeclared file answers False against ANY
    # pattern and pins nothing. With this pair, loosening the arm to a bare
    # `delenv\(\s*"TORTOISE_DB_URI"` reds the second assert.
    assert _is_declared(
        "test_10015_organisation_account.py",
        'monkeypatch.delenv("TORTOISE_DB_URI", raising=False)')
    assert not _is_declared(
        "test_10015_organisation_account.py",
        'monkeypatch.delenv("TORTOISE_DB_URI")')
    # #12631: the `test_13557_13558_reachable_reads.py` row's arm is anchored at BOTH
    # ends, and that narrowing is a CLAIM the row's own comment makes — so it is
    # enforced here, not just written. Scoped to the SAME declared file, per the
    # `test_unknown.py` lesson above. THREE independent widenings red the negatives, one
    # per end of the anchor plus the value: dropping the `^` makes the commented-out line
    # "declared"; loosening the value to a bare variable name makes a different
    # expression pass, and dropping the end anchor accepts trailing text.
    assert _is_declared(
        "test_13557_13558_reachable_reads.py",
        'monkeypatch.setenv("TORTOISE_DB_URI", _uri())')
    assert not _is_declared(
        "test_13557_13558_reachable_reads.py",
        '# monkeypatch.setenv("TORTOISE_DB_URI", _uri())')
    assert not _is_declared(
        "test_13557_13558_reachable_reads.py",
        'monkeypatch.setenv("TORTOISE_DB_URI", uri)')
    assert not _is_declared(
        "test_13557_13558_reachable_reads.py",
        'monkeypatch.setenv("TORTOISE_DB_URI", _uri()); '
        'monkeypatch.delenv("TORTOISE_DB_URI")')
    assert not _is_declared(
        "test_13557_13558_reachable_reads.py",
        'monkeypatch.setenv("TORTOISE_DB_URI", _uri())  # pinned lane')


def test_the_spool_rehearsal_row_covers_only_its_triaged_values():
    """#14318: the `test_spool_drain_rehearsal.py` row is VALUE-scoped, in both directions.

    The file legitimately mutates the URI with three values and no others: a
    production host (the refusal IS the measurement), the legacy loopback lane that
    keeps that refusal from being "refuse all", and the docker test lane the
    `run --mode …` arms drive against `_run`'s own bookkeeping. Every site is
    additionally scoped by `_run`'s target gate answering BEFORE any connection.

    #14318's warning is the reason the arms are value-scoped and not `setenv`-shaped:
    a `docker://`-only row would have authorised the five lane sites while leaving the
    two gate sites red *and* the gate green, and a row matching any `setenv` in this
    file would authorise the next site nobody triaged — the #942 vacuity vector this
    census exists to catch. The negatives are taken against the SAME declared file on
    purpose (the `test_unknown.py` lesson above): a negative against an undeclared file
    answers False against ANY pattern and pins nothing.
    """
    for line in (
        'monkeypatch.setenv("TORTOISE_DB_URI", '
        '"bolt://api.premiselabs.co:6379/live-v5")',
        'monkeypatch.setenv("TORTOISE_DB_URI", "bolt://localhost:16379/tortoise")',
        'monkeypatch.setenv("TORTOISE_DB_URI", '
        '"docker://:pw@127.0.0.1:6379/tortoise_test")',
    ):
        assert _is_declared("test_spool_drain_rehearsal.py", line), (
            f"a site this row triaged must be declared: {line!r}")
    for untriaged in (
        # another graph on the same host — a NEW site, not one of the five
        'monkeypatch.setenv("TORTOISE_DB_URI", '
        '"docker://:pw@127.0.0.1:6379/another_graph")',
        # the production host under a different database — the value is the claim
        'monkeypatch.setenv("TORTOISE_DB_URI", '
        '"bolt://api.premiselabs.co:6379/live-v6")',
        # the shape-only widening: a bare `setenv`-matching row would take this
        'monkeypatch.setenv("TORTOISE_DB_URI", uri_var)',
    ):
        assert not _is_declared("test_spool_drain_rehearsal.py", untriaged), (
            "this row must not authorise a value it never triaged — a blanket "
            f"setenv arm here is the #942 vacuity vector: {untriaged!r}")


def test_restoration_exemption_boundary():
    """#2084 pin: the carve-out exemption is applied by TEST-MODULE STEM
    (the documented TEST_NO_REDIRECT_STEMS registry, normalized so the
    documented carve-out mechanism actually fires) and is deliberately NOT
    blanket — allowlisted docker-lane files (test_index_* etc.) stay in the
    census. This is the "documented, not blanket" property from the issue:
    a carve-out's pops are no-ops in its URI-less lane, but the same pop in
    a docker-lane file must still red (pinned by
    test_module_scoped_pop_without_restore_reds via the non-exempt name)."""
    from tests._embedded import TEST_NO_REDIRECT_STEMS
    exempt = _exempt_stems()
    census_names = {name for name, _ in _non_exempt_test_files()}
    # allowlisted docker-lane fixtures stay in the scan set …
    for allowlisted in ("test_index_restore.py", "test_index_cli.py",
                        "test_export_cli.py", "test_hosted_api.py",
                        "test_directional_impl.py"):
        assert allowlisted in census_names, (
            f"allowlisted docker-lane file {allowlisted} must stay in the "
            "restoration census")
    # … while carve-out stems are excluded by name. test_guard is a
    # TEST_NO_REDIRECT_STEMS-only stem (NOT in _EXEMPT_FROM_ENV_MUTATION_
    # GUARD) — it exercises the stem-normalized carve-out mechanism.
    assert "test_guard" in TEST_NO_REDIRECT_STEMS
    assert "test_guard" not in _EXEMPT_FROM_ENV_MUTATION_GUARD
    assert (_TESTS_ROOT / "test_guard.py").exists()
    for carve_out in ("test_guard", "test_reaper", "test_embedded_lifecycle",
                      "test_flip_gate", "test_ops_safety"):
        assert carve_out in exempt, (
            f"carve-out stem {carve_out} must be in the exemption set")
        assert f"{carve_out}.py" not in census_names, (
            f"carve-out file {carve_out}.py must not be in the restoration "
            "census")


# ── Empty-means-unset READ census (#3094) ──────────────────────────────────
# The #2589 → #2930 → #3094 class. `os.environ.get("TORTOISE_DB_URI", D)`
# reaches `D` only when the variable is ABSENT. CI's tier-2 legs export
# `TORTOISE_DB_URI=""` (present-but-empty) and epic #1647's lane contract is
# **empty == unset** (`is_db_uri("")` is False; the redirect seam is
# truthy-gated), so a set-but-empty value defeats the default exactly where it
# is needed: the probe builds a scheme-less URI, `FalkorProjection.from_uri`
# raises `ValueError: Unsupported scheme`, and the module skips with an
# availability-family reason. `tools/skip-guard.py` then reds every tier-2 PR
# — docs-only included — while the job's provisioned falkordb service is up.
#
# The honoring READ is `os.environ.get("TORTOISE_DB_URI") or <default>`: the
# empty string is falsy, so the fallback is reached. (An explicit
# `pytest.skip` on the empty value is the other honest shape — this census
# has nothing to say about it.)
#
# SCOPE BOUNDARY — deliberate, and pinned by the tests below:
#   * ROOTS: `tests/**` and `tools/longmem_eval/**`. The closed #2840 census
#     scanned `tests/**` only, so it was blind to its own
#     `tools/longmem_eval/run.py` fix site: a `tools/longmem_eval/`-only PR
#     selects the `eval` surface and never runs a `core`-only registration.
#     The guard file is therefore registered on `core`, `eval` AND
#     `onboarding`
#     (`test_empty_default_uri_census_is_registered_on_every_surface_it_covers`
#     is the ratchet). `onboarding` is needed because `tests/**` is NOT all
#     `core`: `tests/_html_links.py` is an EXACT `SOURCE_PATTERNS["onboarding"]`
#     entry, and a SOURCE_PATTERNS match REPLACES the `core` fallback in
#     `select()` — so a `tests/_html_links.py`-only change selects `onboarding`
#     and would otherwise skip a census that scans the file. `tools/**` OUTSIDE
#     `longmem_eval/` is not covered — those paths select `api`/`sdk`/`onboarding`,
#     so widening the roots means widening the registration in the same change.
#   * READ spellings only (`get` / `getenv`). The WRITE form
#     `os.environ.setdefault("TORTOISE_DB_URI", v)` — a no-op for the same
#     set-but-empty shape, and the cause of a real #2815 regression — is a
#     separate census with its own issue (#2857: `tortoise/__main__.py` + this
#     same `tools/longmem_eval/run.py`).
#   * the guard governs how the variable is READ, never whether a module may
#     skip (#2815 was resolved by declaring the skips; re-deciding run-vs-skip
#     is #3094's explicit non-goal).
_URI_ENV = "TORTOISE_DB_URI"

#: Inline exemption token. The text after it IS the permission slip — a marker
#: with no stated reason exempts nothing (pinned by the positive control).
_EMPTY_DEFAULT_MARKER = "empty-uri-default-ok:"
_EMPTY_DEFAULT_REASON_MIN = 10

#: The roots the census covers. `tools/longmem_eval/` is a
#: `SOURCE_PATTERNS["eval"]` entry and most of `tests/**` selects `core` —
#: EXCEPT `tests/_html_links.py`, an exact `SOURCE_PATTERNS["onboarding"]`
#: entry whose match REPLACES the `core` fallback, which is why the guard is
#: registered on `onboarding` too.
#:
#: NOT COVERED, ON PURPOSE: `graph-scripts/`. Measured 2026-10-13 at
#: `e797cbd41`: 14 reads of this exact class live there (`decide_licensing.py:43`
#: raises `ValueError: Unsupported scheme` AT IMPORT under
#: `TORTOISE_DB_URI=""`; `decide.py:147`, `parity_sample.py:267`,
#: `pre_migration_snapshot.py:261`, `context_removal_audit.py:143` and the
#: `--uri` argparse defaults of the backfill/fix scripts are the rest — the
#: counted baseline is #8520).
#:
#: Do NOT widen this tuple to reach them. Adding `graph-scripts` would red the
#: census on 14 files the tree rules **kept and frozen**
#: (`docs/plans/2026-08-05-remove-context-field-plan.md` §8.6, `OVERRIDES:`),
#: whose repair §8.6.1 withholds "pending the owner's ruling on #4812" — a gate
#: over them "may say 'no new debt', never 'class fixed'", and #4730 is that
#: gate's designated home. The boundary is a decision with a reason, not an
#: oversight: leave it until #4812 rules.
_CENSUS_ROOTS = ("tests", "tools/longmem_eval")


def _census_sources(
        roots: tuple[str, ...] = _CENSUS_ROOTS,
) -> list[tuple[str, str]]:
    """``[(repo-relative path, source)]`` for every ``*.py`` under ``roots``."""
    out: list[tuple[str, str]] = []
    for root in roots:
        for path in sorted((_REPO_ROOT / root).rglob("*.py")):
            out.append((path.relative_to(_REPO_ROOT).as_posix(),
                        path.read_text(encoding="utf-8", errors="replace")))
    return out


def _module_string_constants(tree: ast.Module) -> dict[str, str]:
    """Top-level ``NAME = "literal"`` / ``NAME: T = "literal"`` map.

    Lets the census resolve the spelling an author is most likely to copy —
    ``KEY = "TORTOISE_DB_URI"; os.environ.get(KEY, D)`` — instead of only the
    bare literal. Module scope only: a function-local rebinding cannot be
    resolved without dataflow analysis, and the census is deliberately static.
    """
    consts: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets, value = list(node.targets), node.value
        elif isinstance(node, ast.AnnAssign):
            targets, value = [node.target], node.value
        else:
            continue
        if not (isinstance(value, ast.Constant)
                and isinstance(value.value, str)):
            continue
        for tgt in targets:
            if isinstance(tgt, ast.Name):
                consts[tgt.id] = value.value
    return consts


def _is_uri_key(node, consts: dict[str, str]) -> bool:
    """True when ``node`` names the URI variable — literal or constant-held."""
    if isinstance(node, ast.Constant):
        return node.value == _URI_ENV
    if isinstance(node, ast.Name):
        return consts.get(node.id) == _URI_ENV
    return False


def _statically_empty_default(node) -> bool:
    """True only for a default a set-but-empty variable does not defeat.

    ``None`` (an omitted default, or ``default=None``) and the empty-string
    literal are the only defaults whose value is the same as what ``dict.get``
    yields for a set-but-empty variable — so their reachability cannot matter.
    Everything else is a default the ABSENT case reaches and the SET-BUT-EMPTY
    case silently loses. Fail closed.
    """
    if node is None:
        return True
    return isinstance(node, ast.Constant) and node.value in ("", None)


def _or_repaired_call_ids(tree: ast.Module) -> set[int]:
    """``id()``s of calls whose own result the enclosing ``or`` repairs.

    In ``a or b`` a falsy ``a`` falls through to ``b``, so the empty value a
    call hands on is repaired **only when that value is what makes the operand
    falsy**. The operand must therefore *be* the call, or reach it through a
    chain that carries the call's value outward unchanged:

    * ``os.environ.get(K, D) or D`` — the operand IS the call (honoring read);
    * ``os.environ.get(K, D).strip() or D`` — a method called on the result
      (:attr:`ast.Attribute` receiver via :attr:`ast.Call.func`).

    A call nested as an ARGUMENT (``_norm(call)``) or inside a CONTAINER
    (``{"u": call}``, ``(call,)``, ``[call]``) is NOT repaired: the wrapper's
    truthiness, not the call's, decides whether the fallback is reached — a
    dict / 1-tuple / list is truthy by construction, so the default is dead
    and the fallback unreachable. Walking every descendant of the operand (the
    pre-review shape) exempted exactly those.

    The LAST operand is never repaired — ``X or os.environ.get(K, D)`` still
    hands the empty value on.
    """
    repaired: set[int] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or)):
            continue
        for operand in node.values[:-1]:
            # Follow the receiver chain only: `x.attr` (Attribute.value) and a
            # method call on x (Call.func). A node of any other kind ends the
            # walk without exempting anything nested below it.
            current = operand
            while isinstance(current, (ast.Attribute, ast.Call)):
                if isinstance(current, ast.Call):
                    repaired.add(id(current))
                    if not isinstance(current.func, ast.Attribute):
                        # `_norm(call)`: the call is the WRAPPER, and the get()
                        # it encloses is an ARGUMENT — not reached.
                        break
                    current = current.func.value
                else:
                    current = current.value
    return repaired


def _marked_exempt(lines: list[str], node: ast.Call) -> bool:
    """True when the offending call carries a REASONED inline marker.

    The marker may sit on any line of the call's own span — the multi-line
    probe shape puts it on the key line. ``# empty-uri-default-ok:`` with no
    text after it is not a reason, so it exempts nothing.
    """
    for i in range(node.lineno - 1, min(node.end_lineno, len(lines))):
        if _EMPTY_DEFAULT_MARKER not in lines[i]:
            continue
        reason = lines[i].split(_EMPTY_DEFAULT_MARKER, 1)[1].strip()
        if len(reason) >= _EMPTY_DEFAULT_REASON_MIN:
            return True
    return False


def _empty_default_uri_reads(
        files: list[tuple[str, str]] | None = None,
) -> list[str]:
    """AST census: UNMARKED ``TORTOISE_DB_URI`` reads with a dead default.

    Flags every ``get``/``getenv`` spelling whose default a set-but-empty
    variable defeats — positional or ``key=``/``default=`` keyword, literal or
    module-constant key, literal or non-literal default (a docker-URI string,
    a module constant, an f-string, a name) — and is `or`-REPAIRED: the
    sanctioned ``os.environ.get("TORTOISE_DB_URI") or <default>`` shape stays
    green (see :func:`_or_repaired_call_ids`).

    ``files`` is an injectable ``[(relpath, source)]`` list (the positive
    control uses it); the default scans :data:`_CENSUS_ROOTS`.

    A file that does not parse is SKIPPED rather than reported: it cannot be
    collected by pytest either, so it reds the run on its own — the census
    does not need to double-report it. (Measured 2026-10-13: zero files in the
    scan set fail to parse, so the branch is a tolerance, not a live hole.)
    """
    if files is None:
        files = _census_sources()
    out: list[str] = []
    for rel, src in files:
        # Cheap prefilter: the census parses ~1,200 files, and only a few
        # percent mention the variable. Keyed on "TORTOISE_DB" (not the full
        # name) so an implicit concatenation — os.environ.get("TORTOISE_DB_"
        # "URI", D), which the parser folds into one constant — still reaches
        # the parser.
        if "TORTOISE_DB" not in src:
            continue
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        # Only the `get`/`getenv` calls can be candidates, so the (more
        # expensive) constant and `or`-repair passes run only on the files that
        # have at least one — most files that mention the variable do not.
        candidates = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and (getattr(node.func, "attr", None)
                 or getattr(node.func, "id", None)) in ("get", "getenv")
        ]
        if not candidates:
            continue
        consts = _module_string_constants(tree)
        repaired = _or_repaired_call_ids(tree)
        lines = src.splitlines()
        for node in candidates:
            key = node.args[0] if node.args else None
            if key is None:
                for kw in node.keywords:
                    if kw.arg == "key":
                        key = kw.value
                        break
            if not _is_uri_key(key, consts):
                continue
            default = node.args[1] if len(node.args) > 1 else None
            if default is None:
                for kw in node.keywords:
                    if kw.arg == "default":
                        default = kw.value
                        break
            if _statically_empty_default(default):
                continue
            if id(node) in repaired:
                continue
            if _marked_exempt(lines, node):
                continue
            out.append(f"{rel}:{node.lineno}")
    return out


def test_no_empty_default_tortoise_db_uri_reads():
    """#3094 pin: no `TORTOISE_DB_URI` read may carry a dead default.

    Before this arm the class had been found twice (#2589, then #2930 as
    "#2589 redux") and fixed twice by hand, in a different file each time. A
    static census is what makes the third recurrence a review-time red instead
    of another red `python-ci-gate` on every open PR.

    A non-empty default is not automatically a bug in the file where it sits
    today — the affected modules DO skip on tier-2, and that policy was decided
    on #2815. It is a bug in the file where the #1436 skip-guard reds: the same
    read, copy-pasted into a module whose skip reason is not in the exempt
    family, tops the matrix. This census is therefore about the READ, not about
    permission to skip: a site whose empty case is handled by a declared skip
    carries `# empty-uri-default-ok: <reason>` and stays green.
    """
    sources = _census_sources()
    # A collapsed scan set would make the assertion below vacuous — the
    # failure mode a green census can hide.
    assert len(sources) > 100, (
        f"the census scan set collapsed to {len(sources)} file(s) — a green "
        "run here would prove nothing")
    offenders = _empty_default_uri_reads(sources)
    assert not offenders, (
        "these files read TORTOISE_DB_URI with a default that a set-but-empty "
        'value defeats (#2589/#2930/#3094). dict.get\'s default is reached only '
        "when the variable is ABSENT, and the lane contract is empty == unset "
        '(CI exports TORTOISE_DB_URI=""). Use the honoring read — '
        'os.environ.get("TORTOISE_DB_URI") or <default> — or, when the empty '
        "case is handled by a declared skip, mark the site "
        "`# empty-uri-default-ok: <reason>`:\n  " + "\n  ".join(offenders))


def test_empty_default_uri_reads_flags_the_class():
    """#3094 positive control: a census nobody has seen red is not a census.

    Pins the detector's surface — every in-scope spelling reds, every
    sanctioned shape stays green, and a marker exempts only WITH a reason — so
    a future narrowing (dropping `getenv`, literal-only keys, or the marker's
    reason requirement) cannot keep the repo census green while the class walks
    back in.
    """
    rows: list[tuple[str, bool]] = [
        ("import os", False),
        ("import tests._live_utils as lu", False),
        ('a = os.environ.get("TORTOISE_DB_URI", "docker://x")', True),
        ('b = os.getenv("TORTOISE_DB_URI", "docker://x")', True),
        ('c = os.environ.get("TORTOISE_DB_URI", default="docker://x")', True),
        ('d = os.environ.get(key="TORTOISE_DB_URI", default="docker://x")', True),
        ('e = os.environ.get("TORTOISE_DB_URI", lu.docker_uri("g"))', True),
        ('f = os.environ.get("TORTOISE_DB_URI", f"docker://{host}/g")', True),
        ('g = os.environ.get("TORTOISE_DB_URI", "docker://x").strip()', True),
        ('KEY = "TORTOISE_DB_URI"', False),
        ('h = os.environ.get(KEY, "docker://x")', True),
        ('i = os.environ.get("TORTOISE_DB_" "URI", "docker://x")', True),
        ("from os import getenv", False),
        ('j = getenv("TORTOISE_DB_URI", "docker://x")', True),
        ('ANN: str = "TORTOISE_DB_URI"', False),
        ('k = os.environ.get(ANN, "docker://x")', True),
        ("# sanctioned shapes stay green:", False),
        ('m = os.environ.get("TORTOISE_DB_URI")', False),
        ('n = os.environ.get("TORTOISE_DB_URI", "")', False),
        ('o = os.environ.get("TORTOISE_DB_URI", None)', False),
        ('p = os.environ.get("TORTOISE_DB_URI", "docker://x") '
         'or "docker://y"', False),
        ('q = (os.environ.get("TORTOISE_DB_URI", "docker://x").strip() or "y")',
         False),
        # A call nested in a truthy-by-construction CONTAINER is NOT repaired:
        # the wrapper is what the `or` inspects, so the default is dead.
        ('q1 = {"u": os.environ.get("TORTOISE_DB_URI", "docker://x")} or {}',
         True),
        ('q2 = (os.environ.get("TORTOISE_DB_URI", "docker://x"),) or ("y",)',
         True),
        ('q3 = [os.environ.get("TORTOISE_DB_URI", "docker://x")] or ["y"]',
         True),
        # ... nor is a call passed as an ARGUMENT to an arbitrary wrapper:
        # `_norm("")` need not be falsy, so the fallback need not be reached.
        ('q4 = _norm(os.environ.get("TORTOISE_DB_URI", "docker://x")) or "y"',
         True),
        # ... while a RECEIVER chain that carries the value outward stays
        # repaired (`call.strip()` on "" is "", so the `or` fires).
        ('q5 = os.environ.get("TORTOISE_DB_URI", "docker://x").strip() or "y"',
         False),
        ('q6 = [_norm(os.environ.get("TORTOISE_DB_URI", "docker://x"))] or []',
         True),
        ('r = os.environ.get("OTHER_VAR", "docker://x")', False),
        # Boundary: a presence-based read yields "" for a set-but-empty
        # variable, so its fallback is never reached either — but nothing is
        # handed to a caller, so there is no dead DEFAULT to census.
        ('s = os.environ["TORTOISE_DB_URI"] if "TORTOISE_DB_URI" in '
         'os.environ else "d"', False),
        ("# a marker with no reason is not an exemption:", False),
        ('t = os.environ.get("TORTOISE_DB_URI", "docker://x")  '
         '# empty-uri-default-ok:', True),
        ("# a REASONED marker is:", False),
        ('u = os.environ.get("TORTOISE_DB_URI", "docker://x")  '
         '# empty-uri-default-ok: #2815 skip declared; converting flips '
         'run-vs-skip', False),
    ]
    src = "\n".join(code for code, _ in rows)
    flagged = {
        int(hit.rsplit(":", 1)[-1])
        for hit in _empty_default_uri_reads([("tests/planted.py", src)])
    }
    expected = {i for i, (_, should_flag) in enumerate(rows, 1) if should_flag}
    assert flagged == expected, (
        "the #3094 census must flag every in-scope dead-default spelling and "
        f"nothing else — expected lines {sorted(expected)}, got "
        f"{sorted(flagged)}")


def test_empty_default_uri_census_is_registered_on_every_surface_it_covers():
    """#3094: a census wider than its registrations is blind where it matters.

    The #2840 census scanned `tests/**` and was registered in `core` alone, so
    its own `tools/longmem_eval/run.py` fix site selected `eval` and never ran
    it (the #2938/#4367 silent-drop class). This pins the property, not the
    declaration: it enumerates EVERY `*.py` under the census roots and requires
    that a PR changing that file alone actually puts this guard in the run set
    (directly, or via a `full` selection, which runs everything).

    Sampling a representative file per root (the pre-review shape) is exactly
    how `tests/_html_links.py` stayed uncovered: it is an EXACT
    `SOURCE_PATTERNS["onboarding"]` entry, so a change to it selects
    `onboarding` and REPLACES the `core` fallback — one arm per ROOT was not
    the complete set.
    """
    import sys

    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    from tools.ci_selection import load_manifest, select

    assert _CENSUS_ROOTS == ("tests", "tools/longmem_eval"), (
        "the census roots changed — re-check that the guard is registered on "
        "every surface they select (`_CENSUS_ROOTS`)")
    manifest = load_manifest()
    guard = Path(__file__).name
    covered = [
        path.relative_to(_REPO_ROOT).as_posix()
        for root in _CENSUS_ROOTS
        for path in sorted((_REPO_ROOT / root).rglob("*.py"))
    ]
    # A collapsed enumeration would make the loop below vacuous — the failure
    # mode a green ratchet can hide.
    assert len(covered) > 100, (
        f"the census roots enumerated only {len(covered)} file(s) — a green "
        "run here would prove nothing")
    # Named so the onboarding-SOURCE_PATTERNS regression stays diagnosable: a
    # per-root sample of two files never reached it.
    assert "tests/_html_links.py" in covered
    blind = []
    for path in covered:
        selection = select([path], "pull_request", manifest)
        if selection.get("full"):
            continue
        if guard not in (selection.get("test_files") or []):
            blind.append(f"{path} -> {selection['surfaces']}")
    assert not blind, (
        f"{len(blind)} census-covered file(s) do NOT run {guard} on a change "
        "to them — the census would be blind to a dead-default read it covers "
        "(#3094):\n  " + "\n  ".join(blind))


if __name__ == "__main__":
    test_uri_env_mutations_declared()
