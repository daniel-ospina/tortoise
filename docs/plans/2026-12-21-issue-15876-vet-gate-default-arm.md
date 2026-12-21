---
title: "Pin the session identity and ground the identifier candidate in test_vet_gate_5005 (#15876)"
type: engineering
domain: platform
doc_status: live
created: 2026-12-21
subjects.team: epistemic-team
ownedBy: epistemic-team
aboutSubjects: ci tests, vet gate S2.2, main-red baseline
aboutObjects: "#15876, tests/test_vet_gate_5005.py, tortoise/extractor_v2.py, tortoise/admission.py"
---

<!-- research-path: docs/plans/2026-12-21-issue-15876-vet-gate-default-arm.md#research -->

# #15876 — pin the session identity and ground the identifier candidate in `test_vet_gate_5005`

**Issue:** `daniel-ospina/tortoise#15876` (P1, `type:ci-test`, `area:ci-tests`, `complexity:standard`)
**Tier:** `task` / `complexity: standard` (task-workflow-standard; the lane's review/VGATE dispatch
enforcement is OFF, so PLAN-VERIFY and the code review are the parent merge chain's harness reviewer
at the PR head).

---

## 1. The confirmed problem

Of the five main-red rows #15876's body tables, four are **already green** on `origin/main`
`a77b873598` when measured with the same carve-out flag and venv:

```console
TORTOISE_TEST_CARVE_OUT=1 .venv/bin/python -m pytest \
  tests/test_capture_install.py tests/test_mcp_surface_eval.py \
  tests/test_ingest_conformance.py tests/test_claude_plugin_bundle.py \
  tests/test_vet_gate_5005.py -q -p no:cacheprovider
-> 3 failed, 420 passed
```

- `test_capture_install::test_a_shipped_pi_seam_byte_change_moves_the_generation` → passed
- `test_mcp_surface_eval::test_every_live_tool_has_a_line` → passed
- `test_ingest_conformance::test_skill_markers_contract` → passed
- `test_claude_plugin_bundle::test_bundled_skills_match_the_served_set_except_the_six_fence_tags` → passed
- `test_vet_gate_5005::test_the_default_arm_arms_the_pass_and_witnesses_it` → **FAILED**

(The two other failures in that run are `test_ingest_conformance.py::test_sdk_success_response_key_set_equal`
and `::test_the_envelope_is_the_sdk_envelope_no_wrapping_layer`, both a fresh `kind_pair_binding`
`KindPairViolationError` from `#17019` — a different root, filed separately.)

The remaining row failed for **two fixture reasons, neither a product defect**:

1. **Unpinned session identity.** `extract_session_v2` mints a fresh id per call when the caller
   passes none (`tortoise/extractor_v2.py:22231` — `session_id = session_id or mint_session_id()`),
   and settlement stamps each point's `source_ref` with `session:<id>`
   (`tortoise/extractor_v2.py:20005`, `_session_source = (_clean_url or (f"session:{_clean_sid}" ...`).
   The test called `extract_session_v2(_Model(), _conv())` twice with no `session_id` and asserted
   `on["embed_list"] == off["embed_list"]`, so the two arms differed on that minted stamp alone
   (`session:session_fc7918f2554f` vs `session:session_765e095d0180`).
2. **Ungrounded identifier candidate.** The `(b)` control expects the scripted entity `#4118` to
   reach the S2.2 gate so it can be judged. Admission now grounds entities against the source turn
   (`tortoise/admission.py:1808` — `if not grounded: demoted_entities.append((entity, UNGROUNDED_ENTITY, reason))`),
   and `_conv()` never mentioned `#4118`, so admission demoted it before VET saw it:
   `admission test: 1 of 3 mention(s) were demoted (ungrounded_entity) ... #4118`.

**Falsifier:** if a pinned `session_id` did not propagate into the emitted `source_ref` (or if
another minted field differed between the two arms), part (a) would still differ after the pin; and
if naming `#4118` in the conversation did not let the entity survive admission and be discarded by
VET's `value.identifier_only.reference` rule, part (b) would still red. Both measured green after
the fix (64 passed in `tests/test_vet_gate_5005.py`).

## 2. Alternatives considered

1. **Normalise/strip `source_ref` in the assertion** — rejected. It would hide any real emission
   difference; pinning the session identity keeps the whole-dict equality the test intends.
2. **Pass a fixed `session_id` only in part (a)** (chosen), and name the ticket in the `(b)`
   conversation — mirrors the test's own docstring: (a) is a clean-emission comparison of the two
   arms, (b) is the same door with one identifier-only candidate that must reach the S2.2 gate.
3. **Delete the assertion / park the test** — rejected. It is the `#10996` V3 evidence that the
   default arm arms the pass and actually discards; it must stay discriminating.

## 3. Complexity + domains

`complexity:standard`, domain `code` (test-only): one test file plus this plan doc; no production
code, no MCP/SDK surface change, no new test file (so no `config/ci-surfaces.yml` change).

## 4. Integration Surface Map

| Surface | Test layer |
|---|---|
| extract session pipeline (`extract_session_v2`, `session_id` stamp) | integration (embedded, scripted model) |
| S2.2 VET gate (`vet_candidates`, mechanical identifier-only rule) | unit/integration |
| admission grounding (`admit_batch`, `ungrounded_entity`) | integration |

## 5. Wiring

| Touch Point | Type | Covered By | Status |
|---|---|---|---|
| `tests/test_vet_gate_5005.py::test_the_default_arm_arms_the_pass_and_witnesses_it` | test | this PR | ✅ |
| `extract_session_v2(session_id=...)` seam (`tortoise/extractor_v2.py:22231`) | function contract | unchanged, exercised with a pinned id | ✅ |
| admission grounding against `edus` (`tortoise/admission.py:1808`) | function contract | fixture conversation now names `#4118` | ✅ |
| no production module changed | — | — | ✅ |

## 6. Implementation steps

1. Pin `sid = "s-vet-gate-5005"` and pass `session_id=sid` to both arms in part (a) and both arms
   in part (b) — proves `on["embed_list"] == off["embed_list"]` compares the emission, not a mint.
2. Extend `_conv(extra="")` and call `_conv("the ticket is #4118")` in part (b) so the scripted
   `#4118` entity survives admission and is discarded by the S2.2 mechanical rule (`fired == 1`,
   `by_rule[RULE_REFERENCE] == 1`).
3. Run `tests/test_vet_gate_5005.py` (64 passed) and the five-row baseline set.

## 7. Rounds

**Rounds:** 1 (verifiers: 0 by lane — dispatch enforcement OFF; the parent merge chain's harness
reviewer is the review at the PR head, class: code)

### Review Scope Contract

**Class:** code
**Risk surface** — what this change can break, each with the check that would catch it:

- R1 the pinned session id masks a real difference between the default and `=0` arms → caught by `assert on["embed_list"] == off["embed_list"]` in part (a) plus the `stats.discarded == 0` / `by_outcome` witnesses
- R2 the `(b)` candidate is grounded but still dropped by admission (so the VET assertion passes over nothing) → caught by `assert "#4118" in off_names` and `mech["fired"] == 1` / `by_rule[RULE_REFERENCE] == 1`
- R3 no product behaviour is altered by the fixture edit → caught by the diff touching only `tests/test_vet_gate_5005.py` + this doc; full `tests/test_vet_gate_5005.py` (64 passed)

**Threat classes** — (not adversarial)

**Out of scope — must NOT be raised** (note, file, do not chase):

- pre-existing defects outside the diff · style/prose preference with no behaviour change
- architectures the plan did not propose · incidental test/fixture shape

**Acceptance:** every `R<n>` has its named evidence, and no open item remains on the declared surface.
