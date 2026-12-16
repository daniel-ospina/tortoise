<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16223#issuecomment-7700490196 -->
<!-- plan-review: cycles=1, status=clean, version=2.3.0 -->
<!-- doc_status: live -->

# Prove worker and SDK readiness at startup

## Scope + Plan — #16223

### Confirmed problem

On `7d00181f4560`, a short private directory lets the worker publish a listening socket atomically.
A longer temporary path can still fit a valid final address but force publication before listen.
The old test always tries one raw connection during a 400 ms delay. The SDK check in the same
file also fails because it searches for old source text. Both behaviors were measured with the
client and the SDK on a disposable installation. Confidence is high.

Use the single [research falsifier](https://github.com/daniel-ospina/tortoise/issues/16223#issuecomment-7700490196).
If the short socket is exposed too early, the real client cannot recover under a controlled
brief delay, a dead path is accepted, or disallowed startup loads the model, halt and investigate
the product behavior. Keep this change test-only. It resolves just the
[SDK startup assertion](https://github.com/daniel-ospina/tortoise/issues/15955#issuecomment-7700534452)
on the shared CI issue.

### Alternatives considered

1. Run everything under a short temporary path. This would leave the direct publication case
   untested and would change unrelated tests.
2. Wait longer, skip on refusal or update the source substring. Each can hide an actual regression.
3. Choose both path conditions explicitly and exercise real SDK initialization. This preserves
   the guarantee when a sibling fits and checks the real client's bounded handling where it cannot.
   This is the chosen approach.

### Complexity and domains

Standard. One test file and its plan. Local Unix worker and SDK startup only. No runtime,
transport, model choice, key management, database schema, deployment or public API change.

### Integration Surface Map

| Boundary | Behavior | Verification |
| --- | --- | --- |
| Worker to socket | Ready at publication on a short address, recoverable bind gap on a long one | Real Unix sockets and worker listener, synchronized startup |
| Client on a stale path | Recover during a brief gap or decline a permanent failure within the allowed time | Existing recovery and refusal tests plus long-name case |
| SDK engine to model | Local warm-up only on the allowed configurations | Real engine initialization, expensive load substituted, private test DB |

### Research

[Measurements, design constraints and failure cases](https://github.com/daniel-ospina/tortoise/issues/16223#issuecomment-7700490196)
cover #14186, #14948 and #15947. The file took 41.26 s on the short root and 27.12 s on
the long one before edits. The [Unix socket reference](https://man7.org/linux/man-pages/man7/unix.7.html)
explains why address lengths must be measured in bytes. Only the supported macOS and Linux runs
are claimed. Preserve the current startup and retry budgets.

### Wiring

| Location on the measured main revision | Role |
| --- | --- |
| `tests/test_14186_embedder_seam_batching.py:1645` | Exercise worker publication under both controlled path conditions in this existing test. |
| `tortoise/embed_worker.py:343-371` and `:419-422` | Worker chooses a sibling where possible and publishes after listen. A long address binds directly. Exercise both via serve. |
| `tortoise/embed_seam.py:754-777` | Client consumes the long path with the existing refusal grace. Do not change peer validation. |
| Same test file at `:1746` and `:1810` | Existing stale recovery and permanently dead cases. Keep the timing bound and use private deterministic path lengths where required. |
| Same test file at `:3198`, `:3596` and `:3620` | Replace the SDK source assertion with real initialization. Preserve the unreadable-backing behavior and remove the obsolete indentation reader if unused. |
| `tortoise/sdk.py:985` and `:17192-17194` | Backing rule and explicit opt-out during engine creation. Caller behavior is the contract. |
| `tortoise/embeddings.py:1350-1384` | Actual warm-up starter and worker. Substitute only at the expensive load boundary. |
| `tests/test_15947_memory_ax_core.py:346` | Existing opt-out coverage runs unchanged as an independent control. |

### Implementation steps

1. After the normal preflights, use one orchestrator MCP cmux checkout. Start with a disposable
   home, no inherited credentials, no real encoder downloads and an isolated database via
   `tools/test_lane.py`. Record the adjacent control suite and the unchanged whole file on both
   temporary roots separately. Read `docs/ONTOLOGY.md` before replacing any assertion. Report
   any failure outside the two established reproductions. Do not change product code.
2. Use a new, private, short ASCII temporary directory below `/tmp` with automatic cleanup.
   Choose a short final name and a second final address of 98 encoded bytes, including the
   directory. Use the same literal address string through bind and connect. Resolving a symlink
   after computing a size can change it. With the short address hold the real listener before
   listen. Prove that no final path is observable during the hold, then release and require an
   immediate raw connection on first publication. An arbitrary wait followed by a connect is
   insufficient.
3. With the long address require the real client to recover from a bind with no listener yet.
   Drive the first refusal, then release the worker via an event, without substituting connection
   results. Keep the real grace for this case. Reuse the existing bounded dead-path and stale
   recovery controls. Make their socket locations independent of the ambient temporary root.
   Bound all waits. Release barriers in finally blocks, close sockets, join threads, propagate
   background errors and prove cleanup before the directory is removed. Keep any temporary
   socket instrumentation local to the test, restoring it on all exits.
4. Exercise the SDK startup behavior in one table. Give every case a fresh store and
   isolated warm-up state. Enable the existing warm-up switch for the enabled cases. Replace
   only the costly load with a signal. Require work on enabled in-process startup and on an
   unreadable backing per the existing safe default. For worker, external, explicit SDK
   opt-out and environment-disabled inputs no local warm-up may occur. Use completed startup
   and joined workers before negative assertions. Restore process state and close the SDK.
   Collapse duplicate helper-only rows only where the new behavior proves the same outcome.
5. Run the complete file twice on Linux with controlled short and long temporary roots, and
   the adjacent SDK controls. Record wall times, total results and every skip. Repeat on
   macOS from the controller at the exact PR commit. Prove each mutation below fails on the
   intended behavior in a disposable copy and restore. Use independent test and code review,
   lint, type and pipeline gates before requesting ordinary review. No manual merge.

### Review Scope Contract

**Class:** code

- R1. A short address is published too early. Force direct bind in the short case. It must
  fail while listen is held. Normal first connect must succeed.
- R2. The client stops retrying or parks. Remove the refusal retry. The long case must fail
  after an observed real refusal. Keep the existing dead-path bound and show an overlong retry
  violates it. Reject an implementation that would also pass with no actual gap.
- R3. Startup ignores the backing or opt-out. Force startup on all backings, suppress all
  startup, ignore the SDK opt-out and reverse the unreadable-backing default independently.
  Each must fail at the affected outcome. A disabled environment must suppress work too.
- R4. A stale signal, leaked thread or fixed path hides a regression. Run both path cases on
  each root, reverse enabled and disabled SDK cases, force a pre-listen failure and verify
  the scoped cleanup finishes without a leaked listener, thread or real model load.

**Out of scope:** other #15955 failures, changes to supported path limits, model loading,
production capacity, shared test infrastructure and the separate #16154 experiment.

**Acceptance:** Both roots pass both previously failing behaviors on Linux and macOS at the
reviewed head. No skipped target, new failure, broader runtime change or lost coverage.
