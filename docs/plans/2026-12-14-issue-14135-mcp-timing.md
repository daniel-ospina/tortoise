<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/14135#issuecomment-7692707019 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->
<!-- doc_status: live -->

# Account for time before MCP tool execution

## Scope + Plan — #14135

### Confirmed problem

On 14 December 2026, [the timed reproduction](https://github.com/daniel-ospina/tortoise/issues/14135#issuecomment-7692707019) on main `a12ea683e24a` held an authenticated MCP search for 121.12 ms before FastMCP handed it off. At the wait limit, the internal event put the entire 138.1 ms before the first read in `other`. The deployed build `6cd1eb6469ee` showed the same gap with no graph argument. These were disposable fixtures. Confidence is high for the missing boundary. A nonzero `dispatch` covering that pause on untouched main would disprove the diagnosis.

This makes the latency in #16154 harder to explain. Measuring the interval cannot make a slow request faster or tell us how much of it was CPU contention.

### Alternatives considered

- Close the interval at entry to the outer MCP wrapper. This omits its checks, optional graph selection and FastMCP middleware.
- Close it at the first read. This sweeps the tool's own setup into dispatch. Putting it in capture alone misses search altogether, as [the issue history](https://github.com/daniel-ospina/tortoise/issues/14135) records.
- Use the common inner handoff after middleware. It includes both routes and leaves any subsequent unmeasured work in `other`. This is the proposed boundary.

### Complexity and domains

Standard workflow for one private timing boundary and one driven behaviour test with read and capture cases. Domains are hosted MCP transport and read diagnostics. No new public field, data collection, service or permission.

### Integration Surface Map

| Surface | Observable proof |
| --- | --- |
| Authenticated HTTP MCP search, implicit graph and explicit default | Drive both through FastMCP and the real wait-bound code. Inspect the internal breach event and the caller's refusal from the same request. |
| Authenticated MCP session capture through the same wrapper | Reach `capture_gates` before a write and observe the internal split and unchanged caller view on a disposable refusal. |
| Read timeline, unmarked call and unbound context | Check the elapsed parts and the first mark, a fresh non-read after the search and the existing no-binding behaviour. |
| Transport and public contract | Retain the single refusal and one breach, wire snapshot, request deadline and REST controls. Run the existing transport and read suites and surface check. |

### Research

[Evidence, reproduction, falsifier and decisions](https://github.com/daniel-ospina/tortoise/issues/14135#issuecomment-7692707019) cover both tested revisions and the aggregate breach counts. Respect #10893 and #14086 on elapsed time, #3834 on one outcome and #9762 on graph resolution inside the dispatch task. The older description of captures that never mark a stage is superseded by the current #14232 capture path in the wiring table. A change to the common handoff must cover any armed request. The existing part name measures a span including authorization and scheduling. Keep these causes indistinguishable. Preserve the rule that timing parts are internal. No recorded decision needs reversing.

### Wiring

| Site at `a12ea683e24a` | Role and change |
| --- | --- |
| `tortoise/hosted_api.py:7528-7557`, `:12153` | Outermost wait middleware binds the timeline and closes `middleware`. REST already notes `dispatch`. Leave both alone. |
| `tortoise/mcp_server.py:3598`, `:3374-3382`, `:1829-1834`, `:1739-1742` | Installed wrapper's outer path performs checks and dispatches directly or through graph resolution. Both call the original with middleware enabled. Preserve scopes and deadlines. |
| `uv.lock:614-615`, FastMCP 4.2.7 `fastmcp/server/server.py:1715-1744`, `tortoise/mcp_server.py:3374-3376` | FastMCP calls back into the wrapper with middleware disabled. At the start of this inner branch, call the existing `tortoise.read_stages.note("dispatch")` before forwarding. Subsequent tool resolution and setup fall outside this interval. No second dispatch or event. |
| `tortoise/read_stages.py:248-274`, `:380-437`, `:571-581` | Keep the existing cursor and vocabulary. A note ends an interval, an unbound or late note has no effect, and only a mark makes parts publishable. |
| `config/surface-manifest.yml:2304-2309`, `tortoise/mcp_server.py:8070-8092`, `:11698-11707`, `tortoise/hosted_api.py:24732-24737`, `:24772-24811`, `tortoise/read_stages.py:502-511` | HTTP `tortoise_ingest_knowledge` with a turn list goes through session capture. Its first mark arms the cursor at `capture_gates` before the recording policy check. Preserve the capture path, including the recording-disabled refusal. |
| `tortoise/mcp_server.py:1934-1959`, `tortoise/read_stages.py:510-535` | Internal breach receives the full snapshot. Preserve transport refusal ownership and the caller view that removes the parts. |

### Implementation steps

1. After fresh collision checks, use one orchestrator MCP cmux worker. Extend `tests/test_10893_pre_handler_parts.py` with a single parametrized behaviour test on a disposable graph. Exercise `tortoise_search_knowledge` via authenticated HTTP with no graph and with `graph="default"`. Use a bounded hold in query encoding, release it in cleanup, and observe the actual breach through the existing event sink. Require the expected search stage and refuse to count a setup timeout as evidence.
2. Make the two sides distinguishable. Advance a request-local test clock for `read_stages` only by known, different amounts immediately before the inner callback and on entry to the original core path. Anchor it to transport arrival. Do not change the event loop's clock, wall-clock deadline or process-wide `time.monotonic`. Require the former increment in `dispatch` and the latter in `other`. Include a positive transport preamble and compare the parts to the measured total within 0.2 ms for three rounded parts. Show the missing boundary fails on the unmodified source.
3. Add only the inner note in `tortoise/mcp_server.py`. Rerun both cases. Remove the note and move it to either side of the two artificial intervals in disposable mutations. Each must lose the corresponding measured attribution. Compare serialized `wire_snapshot()` at identical stage times with and without the note and check the actual refusal for leakage. Confirm an unmarked call gets no decomposition.
4. Exercise the authenticated HTTP turn-list capture on a disposable tenant with recording off. Use the same controlled timing increments. Hold the policy check at `_session_recording_allowed_off_loop` with a bounded barrier, then return the disabled verdict in cleanup. Assert one named breach at `capture_gates` with the two measured parts, no parts in the refusal, no Session stored even after release, and a fresh unmarked request without parts. A mutation limiting the note to searches must fail this case. No production ingestion or capture code edits.
5. Run the affected suite with `tests/test_10893_read_stage_attribution.py` and `tests/test_transport_wait_bound.py` via `tools/test_lane.py`. Check the MCP/SDK surface, independent code and test reviews, CI and attestation on the exact PR head. After an ordinary release verify attribution only on naturally occurring armed read breaches. An absent breach leaves that check unknown. Roll back by reverting the internal note through review if attribution or wire behaviour regresses.

### Review Scope Contract

**Class:** code

**Risk surface** includes the four observable risks below.

- R1. Missing or premature handoff on either path. Both timed searches must attribute the first controlled interval to `dispatch`. Deleting or advancing the note must fail.
- R2. Over-counting later setup, double-counting or shifting elapsed time. The second increment stays in `other`, the parts reconcile with `pre_handler`, and moving the note past that increment must fail.
- R3. A diagnostic leaks to the caller or changes the outcome. For each search and capture check the serialized wire snapshot and refusal, one named breach, existing transport deadline and duplicate-event controls, and unchanged surface manifest.
- R4. Timing misses an armed capture, escapes its request or arms an unmarked tool. Require both measured components at the capture gate, a disabled recording check with no persisted Session, no parts on the following unmarked request, existing unbound and late-note controls, and intact REST tests.

**Threat classes** (not adversarial).

**Out of scope — must NOT be raised** as blockers unless caused or made reachable by the change, or if they defeat the objective.

- Pre-existing defects unrelated to these risks, internal prose and incidental fixture shape.
- CPU or database sizing, encoder scheduling, new telemetry, edits to capture policy or persistence and redesigns outside the proposed boundary.

**Acceptance:** Every risk has its named evidence on the reviewed head, with no unresolved in-scope findings. A hosted check is reported separately after release.
