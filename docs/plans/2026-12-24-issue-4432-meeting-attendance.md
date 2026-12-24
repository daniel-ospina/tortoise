---
title: "Preserve confirmed meeting attendance (#4432)"
type: engineering
domain: product
doc_status: live
subjects.team: epistemic-team
aboutSubjects: epistemic-team
aboutObjects: "#4432, Preserve confirmed meeting attendance"
created: 2026-12-24
---
<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/4432#issuecomment-8018286512 -->
<!-- plan-review: cycles=4, status=clean, version=2.3.0 -->

# Preserve confirmed meeting attendance

**Goal** · Preserve an explicit attendee link to the actual meeting during v2 session and document ingestion. Keep #4432 open for proposal attribution and the extractor vocabulary work coordinated with #17200.

**Confirmed problem** · High confidence for the deterministic path. [Fixed S2 outputs](https://github.com/daniel-ospina/tortoise/issues/4432#issuecomment-8017540827) emitted the relation, yet the graph retained no such Event edge. At 0eaebd28e9 `tortoise/extractor_v2.py:16471` reads `r_src = _resolve_relation_endpoint(src, exact, folded)`. The Event is written separately in `tortoise/sdk.py:30824` (`for ev in payload.get("events", []) or []:`). The relation writer receives `self, out.get("relations") or [], entity_index,` at `tortoise/sdk.py:31052`. A missing confirmed Event link on reopen or an invented link to an unresolved target falsifies this fix.

**Alternatives** · A prose assertion retains disputed testimony but cannot answer a structural participant query. A second meeting Object splits the actual event from attendance. Use the existing typed relation and the Event's returned ID. Standard complexity, backend only. Preserve the existing ontology, public signatures, credential checks and relation writer.

## Integration Surface Map

Fixed S2 payload → final emission → SDK write → real graph → reopen and replay. Check both modes offline. The test covers the structural assertion supplied by the model. It cannot grade model interpretation of free text.

### Wiring

| Caller or consumer | Behavior | Evidence |
|---|---|---|
| v2 prompt and assembly in `tortoise/extractor_v2.py` | Permit confirmed participation against one final Event, preserve existing orientation and canonical predicates | Forward, reverse, duplicate, missing and ambiguous references |
| `_extract_session_v2` in `tortoise/sdk.py` | Use the written Event ID only for eligible attendance, exclude duplicate event-shaped entities and preserve other endpoint resolution | Session and document integration including name collisions |
| `apply_relation_edges` and projection | Use existing rules. No second writer, implicit performance or fabricated endpoint | Exact endpoints, counts and original quotation across reopen and replay |

### Task 1 · Resolve the typed assertion

**Intent** · Keep participation distinct from mere mentions and intentions.
**Acceptance** · Only a uniquely bound explicit relation creates attendance. Invitations and disputed accounts supplied as statements remain statements.
**Files** · Modify `tortoise/extractor_v2.py`, `tortoise/sdk.py` and the internal planner in `tortoise/relation_write.py`. Test in `tests/test_4432_structural_attendance.py` and `tests/test_10999_batch_story_relations.py`.

1. Reproduce the missing structural edge with fixed replies. Validate one Subject and one distinct Event through their declared types and unique references. Preserve existing entity-only paths for other predicates. Exercise both an Object as attendee and an Object as meeting. Refuse each during assembly with a warning. After assembly also inject an unrelated relation with only an Event matching its destination, so a writer that leaks its Event index cannot hide behind the assembly filter. Keep a positive attendance link to the same Event.
2. Pass the actual written ID to the existing writer. Check missing or ambiguous endpoints and same-name collisions. Keep a separate Event index used only for the canonical attendance target. Move the stored entity lookup to a shallow copy of the entity index for relation resolution only. Preserve emitted-name precedence by running the existing guard on that copy. The base currently mutates the original at `tortoise/sdk.py:31048` (`if not (_sid and _sname) or _sname in entity_index:`) and counts that mutated mapping at `tortoise/sdk.py:31138` (`"entities_written": len(entity_index),`). Count the original emitted names only. Two emitted entities plus one stored product and one meeting yield a receipt of two. Preserve declared Event-kind endpoints in entities[] for direct assembly calls without payload_events, including reversed core:review and venture:disbursement. Keep the result independent of order. Never mint a meeting simply to satisfy a link.
3. Run `uv run python tools/test_lane.py run -- tests/test_4432_structural_attendance.py tests/test_extractor_v2.py tests/test_14936_semantics_decision1.py tests/test_15147_participation_predicate.py tests/test_relation_write_11237.py tests/test_10999_batch_story_relations.py -q`. Compare unrelated baseline failures separately. Check SDK exposure and replay.

### Review Scope Contract

**Class:** code

- R1 · Confirmed attendance lost or reversed → compare exact Subject and Event IDs across both modes, reversed input, fresh open and replay.
- R2 · False attendance → invitation, disputed testimony, missing or ambiguous endpoint controls, no implicit performs, keep quoted claims. A non-Subject attendee and a non-Event target each warn and leave zero participation edges in session and document modes.
- R3 · Duplicate meeting or collateral change → one Event, no duplicate Object, unrelated same-name entity and other predicates still resolve correctly. In both modes assert the entity receipt excludes Events and exercise a stored same-name entity and a meeting together. Attendance must reach the meeting and the unrelated relation must reach the stored ID. In each mode a neutral related link to an Event-only name must warn about the missing entity and leave no edge while the same name resolves for attendance. Removing the predicate check must break this control.
- R4 · Bad references silently disappear → assert warnings naming the missing endpoint and zero invented links, Objects or Events for a missing meeting in both modes. Retain the single real meeting as a positive control.

**Threat classes** · (not adversarial)
**Out of scope** · Live model quality, proposal notation, unrelated baseline test drift, stylistic preferences and alternate architectures.
**Acceptance** · Evidence for all four risks and no defects introduced or exposed by this change.
Record the full implementation commit SHA from `git rev-parse HEAD` with each test command and its output. Repeat on the final clean checkout after any fix or rebase. A failure to run is not a pass.

### Verification evidence

On base `3ec767c89402f0d5ad17453a8445e1cfa42a52d9`, 16 attendance cases failed before the fix. Removing the predicate check from the updated writer broke the isolation control in both ingestion modes. Two additional cases reproduced incorrect attendance when the same title appeared on different dates. The fix keeps the ambiguity through content deduplication. Repeated evidence for the same date remains eligible. The tests supply fixed model replies and exercise the actual graph writer. They do not measure how often a model recognizes attendance in prose.

The first independent verification caught a failure in the advertised vocabulary test. Its generic example used two entities and an empty Event list for every verb. For `participatesIn`, the test now supplies a Subject and a meeting in `events[]` as required by ONTOLOGY §3.6. It still exercises every advertised verb. A separate negative control requires rejection, a counted drop and a warning for the original pair.
