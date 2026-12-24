---
title: "Identify what business work tests without changing belief (#17200)"
type: engineering
domain: product
doc_status: draft
subjects.team: epistemic-team
aboutSubjects: epistemic-team
aboutObjects: "#17200, Identify what business work tests without changing belief"
created: 2026-12-24
---
<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/17200#issuecomment-8018337520 -->
<!-- plan-review: cycles=5, status=clean, version=2.3.0 -->

# Identify what business work tests without changing belief

**Goal** · Find what a plan set out to test and what each attempt actually examined. This is the structural prerequisite for #17200. The separate proposal role, MCP usability, hosted parity and private agent evaluation remain open on that issue.

**Confirmed problem** · High confidence from the [base rerun](https://github.com/daniel-ospina/tortoise/issues/17200#issuecomment-8019073124) of the structural probe. Mentioning a claim, requiring it for a strategy and explicitly testing it answer different questions. A test that fails to produce an observation still has a target. An existing relation that already preserves exact test intent, attempt targets and revision scope without epistemic effects would invalidate the need for another predicate. A belief or trust change from a target link alone would invalidate the implementation.

**Alternatives** · A topic tag loses the work or run that tested a claim. An inference or dependency can give intent an evidentiary effect. Adding a new hypothesis entity duplicates the identity of a statement. Use a single core structural predicate with two read directions. Require owner approval of [the exact wording](https://github.com/daniel-ospina/tortoise/issues/17200#issuecomment-8018847755) before changing the canonical ontology or shipping. Complex, ontology and backend. No new MCP tool, public method or automatic extractor predicate.

## Integration Surface Map

At base 0eaebd28e9 the pair resolver consumes `for row in CORE_RELATIONS:` (`tortoise/kind_pair_binding.py:399`). The record contract is distinct (`tortoise/projection/edges.py:1563`, `RECORD_CARRIED_STRUCTURAL_RELS = frozenset({`). EP traversal uses `EP_TRAVERSAL_RELS: frozenset[str] = frozenset({"IMPL", "NAND"})` (`tortoise/ep.py:118`). Test trust separately. Declare allowed pairs once using core kinds. Reuse the existing resolver and registry inheritance, keeping endpoint layer constraints alongside the declarations. At base these protections are absent. Reserve the predicate and reject override attempts as part of this change.

### Wiring

| Surface | Intent | Test |
|---|---|---|
| Core register and relationship allowlists | WorkItem or plan Object and experiment Event to non-operator statement Point only | Core and loaded packs, known relation checks |
| Structural SDK, cache-declined and mixed batch writes | Validate actual layer, kind, operator flags and pair before recording | Valid pairs, wrong layer, absent kind, operator, reversed and label misuse |
| Journal fold | Recover exactly one directed fact per pair, never silently transfer a corrected target | Retry, supersession, invalid replay, fresh reopen |
| PostgreSQL relation upsert and record reads | Suppress malformed pairs at projection, preserve well-shaped history | Query actual rows and read the scoped view under the app role |
| Record restore including caller-supplied views | Reject malformed pairs before planning the write | Compare restored edges with expected pairs independently of SQL |
| Incoming and outgoing reads | Recover work, attempt and target IDs separately | Many-to-many round trip and unrelated mention |
| Confidence and source trust | No propagation from intent | Compare to absent target and independent support and refutation |

### Task 1 · Declare a neutral structural relation

**Intent** · Separate testing from endorsement.
**Acceptance** · The registry and resolver portion of R1 holds. Writer and storage checks follow in Task 2.
**Files** · `tortoise/pack_registry.py`, `tortoise/kind_pair_binding.py`, `tortoise/security.py`, `tests/test_17200_structural_tests_relationship.py`.

1. At base, manifest relations are validated at `tortoise/pack_registry.py:3326` and enforcement keys at `:3888`. Reject attempts to declare or remap the reserved predicate, add an inverse alias, or configure a per-predicate downgrade. Test a modified copy of a valid dev manifest, first clean and then with a conflicting mechanism and with an enforcement override independently. Require distinct `reserved` errors naming the key under `ontology.relations` and `extraction.enforcement.relations` respectively. Test both together too. The generic undeclared-key error (lines 3908–3912) is insufficient. Leave `CORE_PREDICATES` (line 835) unchanged. Default pack severity must never relax this rule. Retain SKOS inheritance.
2. Bind allowed kinds and layer constraints to the three core rows. Pass resolved operator flags as `from_is_operator` and `to_is_operator` through internal `enforce_kind_pair` and `kind_pair_verdict` (base `tortoise/kind_pair_binding.py:918` and `:631`). For this predicate alone the resolver returns `mismatch` for absent, blank, unknown or unclassified kinds, reversed pairs, wrong labels, operators even with a valid statement kind, mechanism misuse or unavailable registry. Live enforcement raises `KindPairViolationError` on mismatch regardless of pack policy. Keep the normal unknown-kind abstention and severity rules for all other predicates, including `tests/test_11656_endpoint_kind_binding_gate.py:148`. Test both outcomes with and without a registry.
3. Run `uv run python tools/test_lane.py run -- tests/test_17200_structural_tests_relationship.py -k "registry_contract or reserved_predicate or strict_verdict" -q`, then `uv run python tools/test_lane.py run -- tests/test_security.py tests/test_11656_endpoint_kind_binding_gate.py -q`. Keep writer allowlist assertions in Task 2. Prove the manifest and strict resolver tests fail independently when their respective checks are removed.

### Task 2 · Verify the full record path

**Intent** · Preserve intent through replay and prevent cross-layer side effects.
**Acceptance** · R1 through R4 hold across writers, committed records and graph reads. Capture test output against the final implementation SHA and repeat after fixes or rebase.
**Files** · `tortoise/sdk.py` (internal structural writer only), `tortoise/projection/edges.py`, `tortoise/projection/__init__.py`, `tortoise/record_projection.py`, `tortoise/cache_projection.py`, `tests/test_7879_record_chain.py`, `tests/test_9079_edge_lane_declared.py`, `tests/test_9553_class4_structural_edge_records.py`, `tests/test_pack_registry_gaps.py`, and Task 1 contract tests.

1. Register the valid structural and record-carried predicate. Change the catalog pin at `tests/test_pack_registry_gaps.py:846` from 147 to 150, naming each added pair. The same test checks write eligibility at lines 858–863, so run it only after writer registration. Preserve unresolved-ID behaviour at `tortoise/sdk.py:88338` (no edge, public `created: false`). At each live writer validate actual endpoint layers, kinds and operator flags before any journal append. Use Task 1's strict refusal for resolved mismatches, including cache-declined and mixed batches. No invalid row may reach the journal. Leave other predicates and unknown predicate errors unchanged.
2. Check raw row counts against distinct pairs immediately after each retry, after reopen and after rebuild. Require one row per pair. Verify the original version survives supersession in both transfer modes. Give one experiment two statements and its plan only the first. Compare exact incoming and outgoing rows with one-hop reads (`tortoise/sdk.py:42633–42636` defaults to two hops). Repeat after each retry, fresh reopen and rebuild. Replace the first target on the second link to prove the test detects loss. Check isolation from unrelated mentions.
3. Preserve the #11656 replay rule (`tortoise/kind_pair_binding.py:20`, `tortoise/projection/__init__.py:22071`). General replay verdicts are diagnostic and never veto a MERGE. At the existing malformed carrier boundary (`_replay_created_edge` at line 21970), explicitly classify structurally impossible new `edge_type=tests` records with an operator or wrong endpoint layer as malformed. This is a new restriction on that carrier only. Count and report the mismatch in replay stats and the mismatch list, log its record ID and omit the malformed edge without modifying the journal. Validate on the resolved nodes. Never drop a well-shaped carrier because a kind or pack is now unavailable. Such mismatches must still be counted and replayed. The diagnostic predicate reads the user label first (`tortoise/projection/__init__.py:22073`). Select the omission rule by physical edge type alone. Rebuild older Point-to-Point IMPL and NAND records with `label="tests"` twice. Require the original type, endpoints and label, a counted mismatch and no structural copy. Switching omission to the diagnostic predicate must fail these controls. Append a valid target after each anomalous journal record, including each historical inference. Verify that target survives both rebuilds. Truncating replay at the anomaly must fail. Omit a journaled operator with statement kind, a Point source and an Object target even when the record claims valid labels. Preserve a resolved Project Object targeting a statement Point and a formerly available pack relationship. Require a diagnostic for each anomaly on each rebuild, including preserved mismatches. A non-deterministic result or record/graph disagreement blocks release.
4. Guard PostgreSQL independently. `DirectEdgeCreated` maps to `RelationUpsert` (`tortoise/record_projection.py:2283`). Scope the insert at lines 6525–6635 to resolved Object/Event → Point pairs with a non-operator target for `tests` only. Check the scoped Point row by tenant, graph and key, including null operator flags on ordinary statements. Preserve unique resolution for omitted labels before checking shape (`_untyped_endpoint_resolution` at line 6362). Keep the journal intact and diagnose a zero-row insert accurately at line 12810. Preserve unrelated predicates. Run `uv run --extra postgres python -m pytest tests/test_7879_record_chain.py -k 17200 -q` against a migrated disposable pgvector Postgres 16 with `TEST_RECORD_DB_URI` as in the CI database job (`.github/workflows/python-ci.yml:5261`). A skip is no proof. Require exact scoped SQL rows, read view and restored pairs after two replays, with explicit, partial and omitted labels.
5. Guard previously stored rows and directly supplied views independently of the insert. The ordinary restore builds `record_plan(nodes, relations)` before the wipe (`tortoise/projection/__init__.py:23554`). At `tortoise/cache_projection.py:5477–5489` resolve the node pair by label and key, filter malformed `tests` relationships before `relation_statement` (line 5266) and keep the selected count consistent with the filtered plan (`tortoise/projection/__init__.py:23769`). Reuse the journal's structural check, independent of pack availability. Report omitted pairs and preserve endpoints. Feed an unfiltered view directly to `rebuild_from_record` twice. Require only work, run and historical Project links to the statement, with the operator node intact. Assert both `relations_selected` and `relations_written` equal three on both restores. Reverting just the selected count to the unfiltered length must fail. Remove the SQL guard and the restore guard independently and show the corresponding test fails for each malformed pair.
6. Verify derived trust. A tier change clears the reliability cache (`tortoise/sdk.py:87050`). Disable time decay in the fixture, invalidate the cache before each read, require recomputation (`_get_source_reliability` at line 87158) and compare the populated components, mean and independently derived claim prior (`_derive_source_inheritance` at line 59876) before and after linking. Require a non-neutral prior and a measurable response to a real tier change. Only then can a neutral comparison count. Perturb the prior of linked claims and verify failure.
7. Run `uv run python tools/test_lane.py run -- tests/test_17200_structural_tests_relationship.py tests/test_9079_edge_lane_declared.py tests/test_9553_class4_structural_edge_records.py tests/test_9553_class4_structural_edge_carrier.py tests/test_11656_endpoint_kind_binding_gate.py tests/test_pack_registry_gaps.py::TestRelationWriteVerdict::test_shipped_catalog_reports_the_legacy_relations -q`. Separately revert each writer check, replace deduplication with insertion, remove carrier registration, remove the operator guard, remove each endpoint layer guard, veto all mismatches and introduce spurious inference and trust transfer. Record which assertion fails for each mutation, then repeat clean at the final SHA.

### Review Scope Contract

**Class:** code

- R1 · Wrong targets accepted → all three pairs plus negative layer, kind, operator, reverse, registry failure, pack override and mechanism-label cases.
- R2 · Duplicated or indistinguishable facts → repeated public SDK links, many-to-many reads, one experiment testing two claims, independent plan targets, raw counts before and after reopen and rebuild.
- R3 · Replay resurrects a malformed carrier or transfers an old target → validate live, cache-declined, mixed batch, journal, PostgreSQL, independent record restore, legacy inference labels and supersession controls.
- R4 · Intent moves confidence or source trust → compare before and after with non-neutral baseline, recomputed source reliability, inherited prior, a tier change, separate support and refutation controls and real inference recomputation.

**Threat classes** · (not adversarial) Product validation of structural facts. No approval gate or access policy changes.
**Out of scope** · Explicit proposal storage, AX evaluation, live graph repair, other predicates, alternative architectures and prose preferences.
**Acceptance** · Each risk has observable evidence on the final commit. No unauthorized ontology change, regression or unresolved issue on this surface.
