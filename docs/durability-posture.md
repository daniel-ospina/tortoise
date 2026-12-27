---
title: "Durability Posture — the one authority"
type: operations
domain: platform
doc_status: live
created: 2026-09-19
ownedBy: epistemic-team
subjects.team: epistemic-team
aboutSubjects: tortoise
aboutObjects: tortoise
related:
  - issue: 2881
    note: "Canonical durability authority (design round §6)."
  - issue: 2879
    note: "Embedded AOF default is opt-in — documented and pinned, never a production path."
  - issue: 2880
    note: "Self-hosted off-box copy — the rule below is not yet met without it."
  - issue: 9208
    note: "A REFUSED change-feed write is disclosed as a named degraded state, not a silent `[]`."
  - issue: 9557
    note: "R9 — the RECORD's backup (Postgres, the system of record) and the drill that proves it restores. The deployment rows below cover the graph; the first row now covers the record."
---

# Durability Posture — the one authority

> **This is the single source of truth for durability claims.** Any statement
> about what keeps a deployment's graph alive, what it can lose, and what has
> actually been verified lives here. Other files **must not carry a durability
> authority claim of their own** — a mechanism, a loss window, or a verification
> level stated as a promise; they state the rule and link here. (Known stale
> restatements are tracked under *Open items*, not silently tolerated.)
>
> Durability vocabulary — *RPO, backup, snapshot, restore drill, AOF/RDB,
> source of truth* — is **operational, not ontology**. No durability **authority**
> statement lives in `docs/ONTOLOGY.md`, which governs graph vocabulary. That
> document carries only domain-level phrasing — such as the `Object.status`
> rows (`§2`, `§4.3`), the `§4.2`/`§4.3` "registration durability" notes (journal
> survival for `rebuild_all`), and the Episodic-layer "is the truth" lines
> (`§2`, `§5`) — never a durability authority claim.

## The rule

In every deployment that runs a FalkorDB server, **durability = the store's own
persistence plus an off-box copy of it.** Nothing else.

- The **JSONL is a domain event log** — it reconstructs a projection under
  changed fold logic, migrates engines, and audits beyond `:GraphEvent`'s 30-day
  window. **It is never the durability mechanism.** It is written outside the
  store's transaction, so it cannot be the authority, and it is not complete:
  a lane with no `event_log_path` (the hosted write path **when
  `TORTOISE_EVENT_LOG_BASE_DIR` is unset** — `hosted_api._resolve_event_log_path`
  returns None; the gate is `tortoise/sdk.py::TortoiseSDK._get_event_log`)
  journals nothing, pre-#2194/#2295 journals miss first-registration writes, and
  raw-Cypher paths have no event at all — so a wipe-and-replay rebuilds only what
  the log holds, not the graph (`tortoise/consistency.py::recover_from_log`
  documents that partial reconstruction; `tortoise/backup.py:65-77` is RDB-first
  for exactly this reason). A second, non-atomic copy would also be the textbook
  dual-write hazard — the two copies can disagree.
- `:GraphEvent` is the **30-day delivery/audit stream**, not a backup.
- This is the settled industry answer (Delta Lake, Apache Iceberg, PostgreSQL
  WAL, etcd, Neo4j, Memgraph, Debezium outbox): authority stays in a
  store-managed artifact, never in an app-written file outside the store's
  transaction.

**A promise that names no mechanism is not a promise.** Each deployment below
states three things: the mechanism (where the data actually lives),
the honest loss window, and **the strongest verification actually performed** —
existence → checksum → restore drill. Where a restore has never been drilled,
this document says **not drilled**, in those words. Green-looking machinery that
has never been restored is worse than absent machinery: it suppresses the
operator's own backups while reporting health.

### Authoritative node classes across a rebuild

**This subsection is the home of the complete node-class map.** Durability here
has a second, narrower meaning than the deployment rows below: a **graph-resident
class that rides no journal record and is not re-derivable** does not survive
`rebuild_all`, whose wipe is an unconditional `MATCH (n) DETACH DELETE n` and
whose replay is journal-only. Such a class is either **preserved** (captured into
the durable pre-wipe sidecar and restored after replay) or it is **lost** —
there is no third mechanism. Classes that can be re-derived are deliberately
**not** preserved, because preserving them would restore a stale value as if it
were truth.

The preserved set is **declared in code**, not discovered — in **two** homes,
both checked against the doc-consistency test:
`tortoise/projection/__init__.py::_config_classes()` for the keyed nodes
(`:PackInstall`, `:PackManifest`, `:Meta{key:…}`), and the declared
`_SNAPSHOT_SECTIONS` pair for a class whose identity is **composite or which
owns edges** (`:Batch`, `:Session`, and since **#4641**
`:OnboardingState`/`:OnboardingStep`). The first home is bound
**bidirectionally** by that test; the second is a hand-maintained presence
check (the test pins the class names, not the `_SNAPSHOT_SECTIONS` tuple). It
is **not** a completeness gate — a class nobody enrolled still recurs, and
**#2296 contributes its indicators into this subsection** rather than creating
a rival artifact.

**Rescue-file version reservation.** The pre-wipe sidecar's `version` is a
FORMAT gate, and it is a **cross-build contract**, not an in-repo detail: a
build that does not recognise a version must **refuse the rebuild** rather than
accept the file and wipe over a class it cannot see. The reserved numbers are
`1` base (`synthetic_events` and the `:Batch` sections, #3010, plus the
`:Session` pair #3947 added to v1 without a bump), `2` = `1` +
`config_snapshot` (#2814),
`3` **contested** (#5327 claims it for `event_meta` and #5241 for
`graph_identity`), `4` = `2` + `onboarding_snapshot` / `onboarding_step_links`
(#4641) — a **distinct** integer taken *because* `3` is contested, deliberately
carrying neither sibling's section — `5` = `4` + `event_meta` (#4653), and
`6` = `5` + `team_meta` (#5353), and `7` = `6` + `pack_selection` (#9752). Two rules follow. **The constant may only
increase**, and a payload shape that is not a superset of the previous one
takes a **new integer** — reusing a number for a disjoint payload is the
failure the gate exists to prevent, and a build that reuses one reopens the
wipe on a class it cannot see. Because the version check protects only the
build that *reads* it, the section-set refusal in `_validate_prewipe_snapshot`
is not optional: a build that cannot restore a section key must refuse the file
whatever the version says. The two guards are what make the gate symmetric
across siblings that land at different times. This is the #2814 rollout window
one generation on — a
**retired** (entry-less) artifact is stamped with the *current* version, so a
build whose read set excludes it refuses on a retired file until it is deleted.

<!-- config-registry:preserved -->
| Preserved class (authoritative) | Identity property |
|---|---|
| `:PackInstall` | `namespace` |
| `:PackManifest` | `namespace` |
| `:Pipeline` | `pipelineKey` |
| `:PipelineStage` | `stageKey` (composite `pipelineKey\|stageId` — the declared `stageId` is pack-local, so two pipelines may share one) |
| `:Meta{key:'calibration_milestone'}` | `key` |
| `:Meta{key:'config_reset'}` | `key` |
| `:Meta{key:'residency'}` | `key` |
<!-- config-registry:end -->

The `config_reset` entry is the **third state**: a sticky marker distinguishing
"config existed and did not come back" from "never configured". Absence is what
a never-configured graph looks like, so absence can never encode it. It is
**not** a "tombstone" — that is a controlled term in `docs/ONTOLOGY.md` for a
retracted `Point`.

The `residency` entry (#7952) is the completeness marker's declared known-hot
set: graph-only operator metadata. Without it, a whole-graph rebuild would
silently revert a declared-`partial` store to the `complete` default, under
which the §17.2 marker cannot fire.

<!-- config-registry:not-preserved -->
- `:EpMeta` — a monotonic epoch that must be re-baselined with the Points;
  preserving it would pin a stale epoch.
- `:Meta{key:'point_fts_v2'}` — the index watermark, re-created on open.
- `:Meta{key:'event_fts_v2'}` — the index watermark, re-created on open.
<!-- config-registry:end -->

The `:Meta` class is therefore enrolled **key-scoped**. A label-wide `:Meta`
read would sweep the two derived `point_fts_v2`/`event_fts_v2` markers into the
preserved set and restore them as if they were authoritative configuration.

A class whose identity is **composite, or which owns edges**, cannot be a
`_config_classes()` row (that registry carries nodes with a single identity
property). It gets its own declared sidecar sections instead:

<!-- config-registry:preserved-sections -->
- `:OnboardingState` + `:OnboardingStep` + the `COMPLETED_STEP` edges —
  preserved by the `onboarding_snapshot` / `onboarding_step_links` sections
  (**#4641**). The onboarding writers (`tortoise/onboarding/state.py`) use raw
  Cypher that rides no journal record, and `projection` never re-derives any
  of it; the loss is not benign — `fork` is changeable while setup is open and
  the Organization did not inherit its fork (a `compact` org's inherited answer
  stays set-once), and final once setup is complete (#14907 stage 6), so it CAN
  move and a lost change is a wrong checklist, not a cosmetic one; `status` is
  server-owned and gate-written; `member_progress`/`compact` are
  per-org progress. A node-only registry row would have restored the node and
  silently dropped the step edges, so the class rides a section **pair**: the
  node property maps, and `(org_id, step_id)` link pairs. The `onboards` edge
  to the org-anchor `:Subject` is restored from the captured
  `org_subject_id`; the edge carries no section of its own, because it is
  DERIVED from that property. The anchor is journaled on the normal path
  (`sdk.create_subject` emits `SubjectAdded`), so replay re-creates it — but
  `write_onboards_edge` MERGEs the anchor itself, so where a raw/hosted write
  journaled nothing the anchor cannot be rebuilt; the restore then drops the
  edge rather than minting an endpoint-less one, and reports it as
  `onboarding_missing_onboards` (the edge is never silently assumed to have
  survived). Every `COMPLETED_STEP` edge the live graph holds is carried
  verbatim, including a `step_id` outside the canonical vocabulary: the gates
  in `tortoise/onboarding/state.py` count an unrecognised id as an AGENT step,
  so while the edge exists it BLOCKS the grandfathered completion — and
  DROPPING it would UNBLOCK (create) that completion, which is why the
  capture does not filter the vocabulary. The guarantee is "carried or
  refused", never "silently lost": an edge whose endpoints are not both
  strings makes the capture abort BEFORE the wipe rather than drop it.
- `:Batch` + the `Point.batch_id` membership — preserved by the
  `batch_snapshot` / `batch_point_links` sections (**#990**): the
  quarantine/commit marker is raw Cypher that rides no journal record, so the
  sidecar is its only durable copy once the wipe lands.
- `:Session` + the `CONTAINS` edges — preserved by the
  `session_snapshot` / `session_point_links` sections (**#3947** × **#3010**),
  for the same reason: the live turn loop's container write is raw and is not
  re-derived by `projection`.
- `:TeamMeta` — the first-org marker, preserved by the `team_meta` section
  (**#5353**). It uses a bare `CREATE (:TeamMeta {name, created})` with **no
  identity property at all** (five writers: `sdk.org_create`,
  `__main__._cmd_key_create`, and `hosted_api`'s registration / create-org /
  eager-provision lanes), so it fits neither the registry above (whose rows are
  keyed on one identity property — a row would have to invent one) nor the
  container/link sections (which key on `id`). It is **not bookkeeping**: its
  very presence is the `#2789` first-org guard, which is exactly
  `_eager_provision_org_graph`'s `MATCH (m:TeamMeta) RETURN count(m)` probe. A
  rebuilt graph that lost the marker reads **0**, so the next provisioning call
  re-mints it with the control plane's name and a fresh `created` — replacing
  the graph's own team identity on a rebuild the operator asked for. The class
  is **at-most-one by intent** (that probe is the invariant), so the section
  carries at most one entry even though the capture reads every node the graph
  holds: the **earliest `created`** wins, deterministically, and the collapse is
  reported rather than silent — a union that concatenated the leftover and fresh
  legs would *manufacture* a second marker on the sidecar-recovery path, which
  is the state `#2789` exists to prevent. The restore is an idempotent `MERGE`,
  so a partially-restored graph cannot accumulate a duplicate on retry, and the
  post-restore check requires the captured `name`/`created` back **exactly** — a
  concurrent re-provision cannot make the run report a marker it did not
  restore. A marker that came back absent is reported (never a silent success),
  and a rescue file written before this class had a vehicle reports
  `team_meta_state_unknown` instead of assuming the class was never there.
- `:PackSelection` — the per-graph **pack-set marker**, preserved by the
  `pack_selection` section (**#9752**; feature #2728 / PR #8648). ⚠️ **The
  journal-replay route only**: `rebuild_all` captures and restores it, but the
  in-memory `rebuild()` restores the MARKER alone (it captures no
  `:PackInstall` registry), so on that engine the approved set resolves over an
  empty registry — data leg only — until the packs are re-pinned, and the engine
  logs that at WARNING. `tortoise migrate-db` preserves neither this class nor
  `:TeamMeta`, because it replays a legacy journal into a freshly created target
  and the sections are captured from the graph about to be wiped. The two are
  **not** reported alike on that route: this class is elevated to `state_unknown`
  rather than a verified success (#11866), while `:TeamMeta` is reported **only
  when its gap is non-zero** — an empty capture leaves `team_meta_gap` at `0`, so
  on the common run neither the warning nor the migrate result dict carries it,
  and a leftover rescue file that cannot say DOES fire the route's `#5353`
  warning. It is ONE node
  per graph with **no identity property at all** (`pack_state` MERGEs
  `(s:PackSelection)` — the graph is the isolation boundary, so no id is
  needed), so it fits neither the config registry above (a row keyed on one
  string identity property captures NOTHING — `_capture_config_snapshot`
  silently skips an instance whose identity is not a string, which is the inert
  fix the #9752 decision relay rules out) nor a container section (keyed on
  `id`). Its **presence** is the state: it is what makes an intentional EMPTY
  set expressible, what suppresses `get_tenant_packs`' self-heal, and what
  carries the `revision` the per-graph `PUT` uses for optimistic concurrency. A
  rebuilt graph that lost the marker reads as **never configured**, so
  `resolved_pack_set` falls back to the records/data/union arms — a pack the
  admin **removed** is re-admitted into the approved set, its `revision` resets
  (measured: `configured=True revision=1` → `configured=False revision=0` with
  one `removed` row), and the Settings copy then claims the catalog union over a
  set that still holds that namespace. The class is **one per graph by
  construction**, so the section carries at most one marker: the **highest
  `revision`** wins — the value an optimistic-concurrency client holds, so the
  highest published token is kept; that is NOT the same as "the newest decision
  wins", because a re-pin on a wiped graph restarts `revision` at 1 and a
  pre-crash leftover then outranks it — a collapse is reported rather than
  silent, and the restore is an
  idempotent `MERGE … ON CREATE SET` so a partially-restored graph cannot
  accumulate a duplicate on retry. The post-restore check requires the captured
  property map back **exactly** — a concurrent post-wipe `set_graph_packs`
  cannot make the run report a marker it did not restore. A marker that came
  back absent is reported (`pack_selection_gap`, never a silent success), and a
  rescue file written before this class had a vehicle reports
  `pack_selection_state_unknown` rather than assuming the graph was never
  configured.
<!-- config-registry:end -->

### The one carried high-water mark: `:GraphEventMeta`

The map above is keyed on **node classes**; this entry is a single **counter**,
and it is carried for a different reason. The rebuild wipe destroys
`:GraphEventMeta`, whose `last_seq` is the per-graph allocator handed to
`event_store.next_seq` — and it is **not re-derivable**: `rebuild_all` does not
replay `:GraphEvent` rows at all (**#4664**, consolidated into #5048, unfixed)
and the JSONL journal carries no `seq`, so a post-replay scan reads `null`. Left
uncarried, the next emit MERGEs a fresh counter at 1 and hands out a `seq` the
graph already issued; because `read_after` is `seq > cursor`, every subscriber
holding a cursor at or above the restart **silently under-counts**. That is the
identical harm `hosted_backup._restore_event_meta` (#3902) already prevents on
the backup/restore path.

<!-- config-registry:watermark -->
| Carried class | Carried field | Restore rule after replay |
|---|---|---|
| `:GraphEventMeta` | `last_seq` (high-water mark) | `max(carried, max(:GraphEvent.seq), live)` — the MAXIMUM of the pre-wipe sidecar's value, the replayed log and any counter still in the graph, which is a counter's only safe merge and the value `first_seq` is then derived from; `first_seq` is `min(:GraphEvent.seq)`, or `last_seq + 1` when the log is empty, and is raised only (never lowered). `last_seq` is bounded by `event_store.MAX_SEQ`; `first_seq` is bounded by `event_store.MAX_INT64` and may legitimately sit at `MAX_SEQ + 1` when the log comes back empty |

Defect and vehicle: this entry was added by **#4653**; the durable carrier is
the #2943 pre-wipe sidecar's `event_meta` section, re-established by
`event_store.reestablish_watermark` after every replay pass.
<!-- config-registry:end -->

A counter node **missing** one of its two properties — the legacy shape
`hosted_backup._restore_event_meta` (#3902) already falls back on — is
REPAIRED, not preserved. The monotone clause is `IS NULL OR <` because a NULL
carries no position to preserve: preserving it would report a restore that
never happened, and a NULL `last_seq` would then make the next `next_seq`
evaluate `null + 1`. A `last_seq` of some **other** type (a string) cannot be
compared by Cypher's `CASE`, so it is left in place by the write and REFUSED
loudly afterwards rather than coerced into a value the node does not hold.

`first_seq` is deliberately **not** carried. On this path it is not recoverable
from the surviving log either — the rebuild replays points, not `:GraphEvent`
rows (#4664), so the log comes back EMPTY and `first_seq` is derived as
`last_seq + 1`. That is the truthful floor once the stream is truncated, and it
makes `poll_events` answer 410 instead of returning `[]` forever to a subscriber
parked above the fresh counter (the pre-fix behaviour). Carrying `first_seq`
would only relabel the same truncation. The pre-wipe purge floor is therefore
LOST, which is why the backup/restore sibling
(`hosted_backup._restore_event_meta`, #3902) does carry it: there the
`:GraphEvent` rows are copied, so the floor is there to be carried.

**A write the store REFUSES is disclosed the same way a truncated one is
(#9208).** `first_seq` tells a subscriber its cursor expired; a refused
`append_event`/`next_seq` used to tell it nothing at all — the row was lost,
`poll_events` kept answering `[]`, and "the feed is dead" read exactly like
"nothing happened" (measured on #9124's armed door: a `create_point` left 0
`:GraphEvent` rows and returned success). The loss is now recorded as a NAMED
degraded state (`event_store.degraded()`), per store+graph, and `poll_events`
RAISES `event_store.ChangeFeedDegraded` rather than return a page that cannot be
read as "lost" — `event_store.clear_degraded(<graph>)` is the explicit
acknowledgement, because the events in the gap never reached the store and are
not recovered by a later successful write. The stage is part of the diagnosis:
`append` means the store was read and provably does not hold the row, while
`append-unverified` means the read-back also failed, so "lost" is a guess the
state refuses to make. A graph can fail twice for different reasons, and the
FIRST failure is often the only provable one, so `first_stage`/`first_error` are
kept beside the current pair — overwriting it would have discarded the diagnosis
a reader needs. The 503 detail quotes the first diagnosis whenever its STAGE
differs from the latest (that is the case the sentence about the stage is
warning about); a same-stage repeat keeps `first_error` for
`degraded_graphs()` but the 503 names only the latest message. Over HTTP the
state is a **503** carrying that detail
verbatim, not a bare 500. It is process memory: a peer process cannot see it —
and, the other half of the same scope, a peer process cannot ACKNOWLEDGE it
either. No REST/MCP/CLI surface for the acknowledgement exists yet, so the remedy
is an operator clearing it inside the process that observed the loss
(`event_store.clear_degraded(<graph>)`) or restarting that worker; the 503 detail
says exactly that rather than prescribing to an HTTP client a call it cannot
make. `event_store.degraded_graphs()` backs a `change_feed` block on
`GET /health` — counts per stage, no graph names (that endpoint is
unauthenticated) and deliberately **not** folded into `status`, because one
tenant's refused store write is not this process's liveness and folding it would
restart-loop the worker that holds the only acknowledgement path. It is what
makes the state findable from outside at all. One consumer — the webhook delivery
sweep, which reads `read_after` directly — is NOT covered and is named as a
follow-up rather than implied covered.

**The counter's domain is `0 .. MAX_SEQ`, and the ceiling is `2**53 - 1`, not
INT64_MAX.** `ensure_event_schema` indexes `:GraphEvent.seq`, and FalkorDB
compares numeric RANGES in double precision, where integers above `2**53` are no
longer all representable — so `read_after`'s `WHERE e.seq > $after` **silently
drops** rows in that range (verified on FalkorDB 4.20.4: with the index,
`e.seq > 2**53` returns the row at `2**53 + 2` but not the one at `2**53 + 1`;
without the index both come back). A counter in that range would re-create the
exact #4653 harm — events that exist and are never delivered, with no 410 to
tell the subscriber. `MAX_SEQ` is therefore the last counter value whose next
`seq` is still compared exactly, and the bound is enforced in all three places
that can introduce a value: the pre-wipe validator (untrusted file),
`event_store.capture_watermark` (live counter) and
`event_store.reestablish_watermark` (the write).

**Residual — the ALLOCATOR itself has no ceiling.** `next_seq` is unchanged
by #4653, so a graph that keeps emitting can still walk past `MAX_SEQ` (and
would wrap negative at INT64_MAX) — reachable only at ~9e15 events. An
out-of-domain counter is ALSO reachable without emitting anything, via an
unbounded dump restore (`hosted_backup._restore_event_meta` writes the dump's
value verbatim) or a hand-written node, and that state is what
`capture_watermark` refuses: the rebuild aborts before the wipe rather than
restoring it. Fail-closed, but not a repair; capping allocation is a separate
change (**#5379**).

**Residual — the same gap, one step out.** With the log EMPTY (today's
state, #4664) the floor is `last_seq + 1`, so no cursor survives; but the
moment a replay writes `:GraphEvent` rows again, the floor becomes
`min(:GraphEvent.seq)` and a subscriber parked ABOVE the top replayed `seq` —
served nothing, yet not below the floor — reads `[]` with no 410 while a live
counter sits far above it.
That starvation is the #4664 truncated-stream residual, not a regression from
carrying the counter — the pre-fix allocator starved the same cursor — and it is
why `first_seq` is raised, never lowered.

The carrier is the durable #2943 pre-wipe sidecar (`event_meta` section),
**not** the config registry above: this class has no identity property to key a
node-class entry on, and snapshotting it as configuration would restore a value
as if it were authored configuration rather than a monotonic counter. **#4653**
is the defect.

**A rescue file can carry no watermark, and the outcome is reported rather than
assumed.** Two sidecar shapes do this: a file written before #4653 (version 1 or
2) has no `event_meta` section at all, and a current-version file can carry an
EMPTY one. The loader accepts both on purpose (a legacy file is still the only
record of the graph-only nodes it holds), and the rebuild then logs one of two
ERRORs, neither of which claims a cause the file cannot record:

- **no counter anywhere** — the allocator is left absent, so it restarts at 1
  at the next emit. That is correct for a graph that never emitted and a silent
  under-count for one whose counter a wipe destroyed; the file records only its
  capture-time state, so it cannot tell the two apart;
- **a counter is present but did not come from the file** — a state-UNKNOWN
  signal, like `legacy_sidecar_no_config_record` (#2814): the value is either the
  one the graph already had (the window between the sidecar write and the wipe is
  real, so nothing was lost) or one re-created after that wipe (the pre-wipe
  position is gone).

Only when the file itself carried the mark is the outcome a success.

**A rebuild still requires a QUIESCED graph.** An event emitted between the
pre-wipe capture and the `DETACH DELETE` is destroyed with the node, and because
the journal carries no `seq` its number is lost too — so the allocator can
re-issue that `seq` after the rebuild. The carry closes the entire post-wipe
window and every non-racing path; it cannot close this one, which is inherent to
replacing a graph with a full wipe+replay.

<!-- config-registry:unenrolled -->
*(none)* — every class this section has ever named now has a declared vehicle
above: the onboarding state machine in **#4641** (the `onboarding_snapshot` /
`onboarding_step_links` sections), the event-log high-water mark in **#4653**
(the `event_meta` section), and the last entry — the first-org marker, filed
by #4641 as "its own design step" — in **#5353** (the `team_meta` section). The
block is kept, empty, as the declared home for the next known loss that has no
carrier yet: a class belongs here only while it has NO vehicle, and an entry
here is itself the claim that the rebuild destroys it — which is exactly what
the three issues above removed. (The labels are deliberately not re-named in
this note: the doc-consistency pin asserts that no declared class appears in
this block, so naming one here would read as re-enrolling it.)
<!-- config-registry:end -->

**Operator audit** — read-only; it enumerates the configuration classes the
registry declares, the container nodes the declared sidecar sections preserve
(`:Batch`, `:Session`, `:OnboardingState`/`:OnboardingStep`), the carried
first-org marker (`:TeamMeta`), the carried pack-set marker
(`:PackSelection`), and the one carried counter
(`:GraphEventMeta`) by the query's last legs, so an operator can tell what
survived a rebuild and the query cannot silently under-report after a class is
added. The onboarding rows are pinned by the doc-consistency test (a section's
classes must appear here); the container rows are hand-maintained there too,
but as a presence check — the test does not prove the list is exhaustive, and
the per-Point membership edges (`batch_point_links`, `session_point_links`) are
not enumerated here.

<!-- config-registry:audit-query -->
```cypher
MATCH (p:PackInstall) RETURN 'PackInstall' AS cls, p.namespace AS ident
UNION ALL
MATCH (m:PackManifest) RETURN 'PackManifest' AS cls, m.namespace AS ident
UNION ALL
MATCH (p:Pipeline) RETURN 'Pipeline' AS cls, p.pipelineKey AS ident
UNION ALL
MATCH (s:PipelineStage) RETURN 'PipelineStage' AS cls, s.stageKey AS ident
UNION ALL
MATCH (x:Meta) WHERE x.key IN ['calibration_milestone', 'config_reset', 'residency']
RETURN 'Meta' AS cls, x.key AS ident
UNION ALL
MATCH (b:Batch) RETURN 'Batch' AS cls, b.id AS ident
UNION ALL
MATCH (s:Session) RETURN 'Session' AS cls, s.id AS ident
UNION ALL
MATCH (n:OnboardingState) RETURN 'OnboardingState' AS cls, n.org_id AS ident
UNION ALL
MATCH (:OnboardingState)-[:COMPLETED_STEP]->(s:OnboardingStep)
RETURN 'OnboardingStep' AS cls, s.org_id + '/' + s.step_id AS ident
UNION ALL
MATCH (m:GraphEventMeta)
RETURN 'GraphEventMeta' AS cls, toString(m.last_seq) AS ident
UNION ALL
MATCH (t:TeamMeta)
RETURN 'TeamMeta' AS cls,
       coalesce(t.name, '') + '@' + coalesce(t.created, '') AS ident
UNION ALL
MATCH (s:PackSelection)
RETURN 'PackSelection' AS cls, toString(s.revision) AS ident
```
<!-- config-registry:end -->

## Per-deployment posture

### Derived properties that are STORED, not recomputed

The node-class map above covers *classes*. A **property** can be in the same
position for a different reason — not because it would be lost, but because
recomputing it does not reproduce what the graph held.

**R1 — the embedding STORES: a replay restores it verbatim and never
regenerates it.** A re-embed is a *re-run*, not a replay. `embed(text)` depends
on the model id, its pinned revision and the tokenizer — none of which is a
function of the journal — so re-encoding on replay turns a fold into a silent
re-execution: the same log yields a **different** graph after a model or
provider change. A **creating** producer (the record that computed the vector
from the content riding with it) therefore journals the vector **and** the
identity it was computed under (`embedding_model`, `embedding_revision`,
`embedding_text_hash`). A **re-emitted snapshot** — `PointPromoted`,
`OperatorPromoted`, a re-capture that preserved an older vector — carries the
vector but **no** identity, because that vector may predate a model change and
the record cannot attest an origin it does not know. The replay restores the
vector verbatim either way, *recording* — never resolving — a divergence from
the configured embedder.

The rule is **presence is ownership**: a producer that owns the `embedding`
field always writes the key (the vector, or an explicit `None` when it has
none), and a replay restores it, clears it, or leaves it — it never recomputes.
A key that is *absent* is a pre-#5004 record, where recomputation is the only
behaviour available and is kept deliberately for back-compat.

This is **not** a durability-authority claim — the JSONL is still not the
durability mechanism (see *The rule*). It states what a `rebuild_all` replay of
that log must reproduce. **Paths still outside the rule, each pinned by a test
and filed:** `PointRevised` — the record's `embedding` (including an explicit
`null` clear) is not read on replay (**#5046**); `_update_entity`'s Point branch
journals no embedding line at all — so its caller vector falls back to the
creation value on a rebuild, and the `embedding_verbatim` marker it sets is
**live-only** (**#4094**; the marker is deliberately still set, because leaving
the vector unmarked would trade this declared marker gap for an undeclared
byte-level vector divergence on the LATER, journaled `promote_point` re-emit);
a stale `PointPromoted` predating a `delete → recreate` re-applies the dead
incarnation's derived fields — the `#2884 A7` gate is belief-only by a recorded #785 decision (**#5068**).

**R2 — `:Source`: the per-class test does not hold, so the split is per
FIELD.** `ONTOLOGY.md` §4.7 is the reason this is written as a table rather
than a sentence: the per-*class* claim *“append-only — rows are added, never
updated”* was **false**, and the corrected test binds at the **write/field**
level. `:Source` is exactly that shape. `STORAGE-ARCHITECTURE.md` §3/§9.6 gives
its model — identity is `url`, `contentHash` identifies a **version**, there is
**one node per `url`** (*“the prior version's window is a journal fact,
recoverable by replay”*, §9.6; `ONTOLOGY.md` §4.6 adds that *“a version
transition appends a journal record”*) — so a
re-fetched Source is a **new version of the same identity**, not an in-place
edit and not a recomputation.

`:Source` is therefore **not** declared recomputable as a class. Field by
field (**#5024**; `contentHash` is the row that makes the class-level claim
false):

<!-- source-field-split:start -->
| `:Source` field | Disposition | Why |
|---|---|---|
| `url` | **RECORDED** | The merge key — the node's identity (§9.4: a canonicalised URL, never an embedding). `_upsert_source`/the fold resolve it through the shared `resolve_source_key`, so a variant spelling replays onto the ONE node. |
| `id` | RECORDED | Identity companion. |
| `canonicalUrl`, `urlAliases` | **RECOMPUTABLE** | Reproduced from the record sequence by the shared resolver (`normalize_source_url` + the #5012 S0b alias append), so a URL variant replays onto the ONE canonical node with the same alias list. Not *stored* — there is no separate record for them. |
| **`contentHash`** | **RECORDED** | **The version anchor — and the reason this is not a class-level claim.** A re-fetch *changes* it by definition, so “recompute it” would recompute the thing the record is keyed on. The raw-availability axis (**#3998**, landed) is a third value on the same record. |
| `version` | RECORDED | The live writer's own ordinal. Counting prior records instead would be a second derivation with its own failure modes. |
| `rawState`, `rawStateAt` | **RECORDED** | **The raw-availability axis** (§4.6; **#3998**, landed — owner ruling Option A, 2026-10-14). `rawState` is the recorded act (`present` / `deleted`) and `rawStateAt` is the instant it was recorded — minted on every state-carrying write, not only a deletion. Written by `create_source`/`_upsert_source` and replayed from the `SourceCreated` / `SourceVersioned` records. A `deleted` marker is bounded by `raw_state.RAW_DELETION_MARKER_TTL` (10 days; window registered in `docs/retention-and-deletion.md`). |
| `updatedAt` | **RECORDED** | The instant the transition happened. Minted **once** by the producer and carried on the record; a replay that read `_now_iso()` diverged live vs rebuilt (measured ...57.016262 vs ...57.079810). Legacy records without it `coalesce` to the replay clock. |
| `ingestedAt` | **RECORDED** | The pipeline-arrival instant (§4.6: the documented proxy for the evidence-age clock). Same divergence, same fix (measured ...56.751580 vs ...57.047168). |
| `sourceKind`, `title`, `externalId`, `sourcePath` | RECORDED | Caller-asserted. `sourcePath` is the sanctioned `source_path=` route only (§4.1). |
| `_searchText` | RECORDED | §4.6's coalesce-on-create / overwrite-on-hash-diff fold over `title`. Rides the record like every other clause. |
| open extras (`summary`, `topics`, `sourceDate`, `is_episodic`, `credibilityTier`, `documentKind`, `format`, `sessionId`, `eventId`, …) | RECORDED | `_persist_extra_props` passthrough with `_SOURCE_HANDLED`. ⚠️ `sessionId`/`capturedAt`/`eventId` are minted by the CAPTURE writer, not a caller: they are admitted only for a record that declares itself a capture completion (`_stub_completion`, #5097 — `_SOURCE_CAPTURE_REPLAY_PROPS`), so `create_source(**props)` still denies them (#3998), and the `_stub_completion` discriminator that admits them is itself refused on all three caller surfaces (`create_source`'s `**props` guard, `_sanitize_props`, MCP `_SERVER_MANAGED_PROPS`) — the capture writer is its only producer. `tier=`/tier-form `sourceKind` mirror to `credibilityTier`. |
| `reliability`, `reliabilityComponents`, `reliability_derived_at` | **NOT AUTHORITATIVE** | The #398 **query-time cache**. Recomputed on rebuild by design, not restored — the §3 pattern for a cache. Excluded from the replay-parity assertion for that reason, not for convenience. |
| `validFrom` | **RECORDED** | The CURRENT version's valid-time start (§4.6/#3644). Minted **once** by `create_source` on the SAME clock as `updatedAt` and carried on the record, so the node and every record it journals agree by construction. Written **only** through `_upsert_source`'s hash-diff gate (create, stub completion, real transition) — never on a no-op re-check, never on a hash-less write. **No `coalesce(…, $now)` fallback**: a record that carries none (every pre-#3644 journal line, a stub mint) replays to a source with NO `validFrom`, because an absent start is an **open start** (§4.1/#3654) — a replay-clock stamp would both invent a version start and diverge from the live node. **⚠️ RECORDED does not mean always-current:** `_upsert_document` (`DocumentCreated`) and `_materialize_session_source` (capture) also move `contentHash` and write no `validFrom`, so they can leave a **present-but-stale** start. Since **#5097** the capture writer at least cannot DESTROY one: its trailing `SourceCreated` carries the node's `validFrom` verbatim (the fold's hash-diff arm would otherwise write `$vf = null` and REMOVE the property), so a rebuild restores it — and the same record is how the rest of the block (`summary`/`topics`/`sessionId`/`capturedAt`/`eventId`/`_searchText`/`updatedAt`) survives a replay. Extending the gate to them needs a minted instant that is also replayable; **#3644**, pinned by `tests/test_source_version_window_3644.py::test_pinned_gap__*`. |
| `validTo` | **JOURNAL-ONLY** | The PRIOR version's window close, carried as `previousValidTo` on the `SourceVersioned` record (equal to that record's `validFrom` by construction — §4.6: *“the journal record that opens a new version closes the old one in the same act”*). It is **deliberately not a node property**: there is one node per `url` and it holds the CURRENT version, whose window is OPEN — Cypher cannot write a NULL property, so absent IS the open end. Nothing writes a `:Source` removal yet (#3590 S2 owns the field). |
| `expiredAt` | **declared, never written** | `ONTOLOGY.md` §4.6/§4.7 declare the transaction-time end; no `:Source` writer sets it, because no `:Source` REMOVAL path exists yet — the field's meaning is exactly the decision **#3590** S2 owes (the same decision that keeps Point's `expiredAt` from distinguishing "replaced" from "withdrawn"). A replay cannot lose what no write ever wrote. |
| `previousValidTo` | **RECORDED** (record-only) | #3644: the prior window's close, on the `SourceVersioned` record. Never a node property (`_SOURCE_HANDLED` skips it, exactly like `previousContentHash`). |
<!-- source-field-split:end -->

**The replay fold IS the live writer.** `_fold_source_versioned` delegates to
`_upsert_source` rather than restating its SET clauses. The first cut did
restate them and drifted in three fields (`urlAliases`, `sourcePath`,
`canonicalUrl`) — each a live != replay divergence, found by the review gate
rather than by a test. Parity now holds **by construction**: there is no second
clause list to fall out of sync, and the transition record's own contribution is
the one fact the writer cannot derive — `previousContentHash` (and, since
**#3644**, the prior window's close, `previousValidTo`).

The write path is **repeat-safe** on top of the split: a re-check that finds the
same bytes journals **nothing** (a `SourceVersioned` only when the hash really
transitioned, a `SourceCreated` for a create or a stub completion — a
**hashless** re-check included, which is why "no stored hash" alone cannot
select the create arm),
because §9.6 bounds a version at *“three timestamps and a hash — not a copy of
the artifact”*. The no-op test is over the payload's **own keys**, not “same
hash”: a hash-identical call may still carry a new `summary`, and suppressing
**that** record would trade log growth for a live ≠ replay divergence. Its
polarity is **fail-safe toward recording** — anything it cannot prove unchanged
is written.

> **Residual, pinned not fixed:** `PointRevised`’s embedding arm (**#5046**) and
> `_update_entity`’s Point branch (**#4094**) are the two embedding-path
exemptions from R1; they are orthogonal to R2 and are not widened here.

| Deployment | Mechanism (where the data lives) | Honest loss window | Strongest verification actually performed |
|---|---|---|---|
| **Hosted — the Postgres RECORD (the system of record)** (`tortoise/record_backup.py`, verb `python -m tortoise record-backup`) | An **independent logical dump of the record's own ten tables** (`tortoise-record-logical-dump-v1`: `pg_dump --data-only --format=custom` over `record_projection.THE_RECORD_TABLES`, `--no-owner --no-privileges`), AES-256-GCM encrypted with the SAME key as the graph archives, uploaded with a manifest carrying the ciphertext's sha256, the **column set** of every table and the row counts read **immediately before the dump** (the drill's `cut` read — the artifact's snapshot instant falls inside the dump, so this is deliberately NOT called a snapshot count; see #9795), to **Cloudflare R2 (off-box)** under `record-backups/`; retained to the newest 14 artifacts. **The schema is NOT in the artifact** — its one home is `supabase/migrations`, so a target must carry it (see below). **The connecting ROLE is not the record's app role** (#9801): R6 arms the record as `tortoise_record_app` (`NOBYPASSRLS`), under which every per-table count reads ZERO (the `*_app_tenant` policies read `app.current_org_id`, which this leg never sets) and `pg_dump`'s `row_security = off` default errors outright — so the verb resolves `TORTOISE_RECORD_BACKUP_DSN` (a role that BYPASSES RLS, which R6 names as one of three legitimate purposes) and refuses a connection whose role cannot bypass, naming the role rather than reporting an empty record. | **UNBOUNDED today, and stated as such: no cron invokes the verb yet.** The window is the operator's manual cadence until the job in `docs/infra-runbook.md` §3.5 is deployed; after that it is that job's cadence. Retention on the vendor side is **not** counted on (see the posture note below). | **Restore DRILL EXECUTED 2026-10-22 — against a real `postgres:17`, real `pg_dump`/`pg_restore`, the real migrations, and the real encrypt→upload→download→decrypt path, against in-memory storage: `R2Storage` itself is NOT yet exercised end-to-end (every arm of `tests/test_record_backup.py` substitutes storage), so the transport is the one leg of this claim that is unproven. 56 rows restored across the 9 tables the record had on that date (`session_narrative`, the tenth, landed the same day under #9555 and was therefore not in that artifact) with per-table equality.** Falsifiers observed **red** in the same session: a table forced short → the drill named it; a flipped byte → refused before `pg_restore`; a populated target → refused; an empty record → refused as vacuous; a schema-carrying dump into a migrated target → `relation "node_identity" already exists` (why the artifact is data-only). ⚠️ **NOT yet drilled against the HOSTED Supabase record** (needs a scratch project + the direct DSN) — so the claim here is *"the artifact restores, verified per table"*, not *"the hosted record has been restored"*. The comparison is a **window**, not an exact count, because the record is live: rows committed between the manifest's count and the dump's snapshot are in the artifact and not in the count, so an exact comparison would red a healthy backup on any record with continuous writes (see `docs/infra-runbook.md` §3.5). A scheduled drill that restores into one scratch project also needs `--reset-scratch` (a successful drill leaves the scratch target populated, and every restore refuses a populated target). |
| **Hosted — graph archives** (`tortoise/hosted_backup.py`, `tortoise/backup_sweep.py`) | Per-graph **logical dump** (`tortoise-logical-dump-v1`), AES-256-GCM encrypted, uploaded with a sha256 manifest to **Cloudflare R2 (off-box)**, swept hourly (`registry-backup-cron.yml`, `17 * * * *`). **Gated:** `BACKUP_SWEEP_ENABLED` is fail-closed (default off, `tortoise/backup_config.py:172-180`, `:249`); `deploy-hosted.yml:358-380` sets it true only when every required secret is present. | **≤ 1 h typical / ≤ 2 h worst-case** for *entitled* graphs (`tier ≠ free` AND `backup_enabled`; `tortoise/backup_sweep.py:248-272`) *when the sweep is enabled* (`docs/ops/registry-backup-dr.md` §RPO; achieved age is measured per team/graph via `/v1/internal/backups/status`). An **unentitled** graph has **no periodic archive** — its window is unbounded. With the sweep **off** the same holds; the Pro on-demand backup endpoint (`POST /backups`, `tortoise/hosted_api.py`) and the vendor snapshot below remain. | **Checksum + on-path restore verification; the drill is NOT yet clean.** The live restore path verifies sha256 against the manifest and node/edge counts against the authenticated payload before swapping (`tortoise/hosted_backup.py:3-40`) — that gate is what caught the incomplete dump. A **restore drill was attempted once and FAILED** (2026-09-17, `workflow_dispatch`): `Edge restore incomplete: 9687/10000 linked — dump references missing nodes` (#3894; export defect fixed by #3921, `_DUMP_REVISION = 2` — #3895 stays open tracking a successful re-drill of a real artifact). The scheduled monthly drill (`registry-drill-cron.yml`, #2317) has **not yet run**. Until a real archive restores end-to-end this row is **not drilled to success**; the sweep producing archives is covered by the freshness watcher (#2790 / #2922). |
| **Hosted — vendor platform persistence** (FalkorDB Cloud) | Vendor-managed. Off-box **snapshots every 12 h, 7-day retention** (Startup & Pro); snapshots deleted after 14 days. **Restore creates a NEW instance.** | **≤ 12 h** off-box. In-box persistence (AOF) is **contested** — see below; until settled, treat in-box persistence as unverified. | **Existence only — not drilled.** The cadence and retention are vendor-documented; no restore of a vendor snapshot has been performed by us. |
| **Self-hosted (Docker Compose sidecar)** | FalkorDB sidecar with AOF + named volume (`README.md` self-host path, `docker-compose.yml`) — **on-box only**. Since **#8543** the off-box target is an explicit SETUP-PATH decision (`docker-compose.yml`, `docs/quickstart-selfhosted.md` §Option A2, `website/self-hosted.html`): declare the COMPLETE target (`R2_*` **and** `TORTOISE_BACKUP_KEY`), or set `TORTOISE_OFFBOX_BACKUP_DECLINED=1`; an UNDECIDED (or PARTIAL) target is reported loudly at daemon startup (`tortoise/selfhost.py`). Since **#8544** a complete target also **arms the driver** (`tortoise/selfhost_backup.py`): the daemon sweeps `org_selfhost` to that target on the `TORTOISE_OFFBOX_BACKUP_INTERVAL_SECONDS` cadence (default 1 h, floor 60 s) with the read-back-verified logical dump (`hosted_backup.create_backup` — the same per-graph primitive the hosted sweep calls), and prunes under the shared retention triple (24 h + 7 d + 4 w). A failed run is logged on **every** attempt. `scripts/daily-backup.sh` is a host-specific RDB copy (issue #101) that is not wired into the compose path or its docs. | AOF `everysec` = **≤ 1 s** on a clean host; **total loss** if the host or volume is lost. With a complete declared target the archive window is **≤ 1 h** once the first run lands (the **first run is one interval after boot**, so a deployment that restarts inside that interval has none). A declined/undecided deployment's window is **unbounded** — it produces no archive. | **Not drilled.** AOF is a live on-box artifact, not a backup. The archive *writer* is the production-verified one (sha256 manifest + per-object ledger + read-back coverage proof), but no restore of a **self-hosted** archive has been performed end-to-end. |
| **Embedded (redisLite — eval only)** | RDB file; **AOF off by default** (`TORTOISE_EMBEDDED_AOF=1` opts in — `tortoise/projection/__init__.py:36-45` (`_embedded_aof_enabled`), `:1157-1181`, `:1831`, `:1865`). Single-writer; concurrent writers lose data. | AOF on: **≤ 1 s**. AOF off: **up to the next RDB save or a clean close** — RDB snapshots may never fire for a small graph (#915, #2879). | **Not drilled** (and not a production path). AOF's on-disk artifact is measured when opted in (`tests/test_embedded_durability_claim.py`) — presence, not a restore. |

## The record's posture — the decision, and the half NOT taken (#9557)

Promoting Postgres to the record moved the durability obligation onto Postgres (§3, §14.1 **O1**:
*durability = the store's backup; rebuildability = the journal*). That ruling did **not** say **whose**
backup, and there were two answers. The recorded decision is:

- **ADOPTED — an independent off-box logical dump we hold** (`tortoise/record_backup.py`, above). It is
the only option that yields an **artifact**, and an artifact is the only thing a drill can restore.
It is consistent with the ruling, not a departure from it: the artifact is a **backup of the store**,
never the journal replayed.
- **NOT ADOPTED — the vendor's managed backups / PITR alone.** Not as a matter of taste. A PITR
restore is **in place**: *"we download the latest available physical backup **to the project** and
partially restore the database"*, and *"The project is inaccessible during this process"* — so it
produces no artifact to restore into a scratch record. And *"When you delete a project, we
permanently remove all associated data, including any backups stored in S3"*: the copy meant to
protect the record would live inside the thing it protects, under the same account.
- **NOT DECIDED HERE — buying PITR as an RPO upgrade.** It is a **cost-bearing owner decision**, so it
is left as a recorded, priced option rather than silently enabled: **$100/mo per seven-day recovery band**
(fourteen days ≈ $200, twenty-eight ≈ $400), on Pro and Team alike, **not covered by the Spend Cap**, and it **requires
at least a Small compute add-on** (≈$15). Two vendor facts that bear on buying it: PITR **replaces**
daily backups rather than adding to them (*"If you enable PITR, we will no longer take Daily
Backups"*), and the newest restore point *"could be significantly behind the current time"* when the
database has had no recent activity — which weakens "RPO = seconds" for a low-write record.

The two are **not substitutes**: the dump buys an artifact we own and can prove; PITR buys a finer
recovery point. A deployment may hold both, and holding the dump is what makes turning PITR on safe.

### What the record artifact does NOT cover (recorded here so it cannot be assumed away)

- **The control plane.** The artifact is the record's own ten tables. The record's foreign keys
  reference `public.organizations(id)` and `public.graphs(org_id, id)`, and **no module in this tree
  backs those up** — a restore target must already carry them (`docs/infra-runbook.md` §3.5
  precondition 5). So the artifact restores the record **into a surviving tenant**, not into a fresh
  project: after loss of the hosting project the tenancy rows (and their ids) are gone with it. That
  gap predates this row and is tracked as its own decision (#9745) — it is stated here rather than
  solved by this mechanism.
- **Bucket-lock immutability.** Both archive prefixes are covered by live $0-extra-storage R2
  bucket-lock rules (`docs/ops/registry-backup-dr.md` §#2319; owner decision 2026-12-27, #9746):
  `backups/` (**1 day**, matching the existing 24-hour hourly graph window) and `record-backups/`
  (**3 days**, inside the 14-artifact record retention; the prune tolerates locked deletes until
  objects age out). `ops/*` and `quarantine/*` remain unlocked.
  `prune_record_backups` tolerates locked deletes cleanly without orphaning manifests.
- **Key rotation.** The artifact is encrypted with the same key as the graph archives and restores
  through the same candidate chain (active + retained previous, #2318) — so a rotation does not strand
  retained artifacts while the previous key is still configured. Once the previous key is dropped, a
  retained artifact written under it is unreadable by design.

**Sources read 2026-10-22** (vendor documentation; the full brief with quotes, per-tier tables and its
`NOT VERIFIED` list is recorded on #9557): Supabase *Database Backups*,
*Manage Point-in-Time Recovery usage*, *Pricing & Fees*, *Connect to your database*. One citation is
deliberately kept narrow: "not available for direct download" sits in a subsection about **disabling
PITR**, and the daily-backup docs imply downloadable daily backups exist for legacy logical-backup
projects — so this decision rests on the two facts that are unambiguous (in-place restore; backups die
with the project), not on a general "nothing is downloadable" claim.

> These rows describe **data-plane durability**. Deletion and retention windows
> are a separate promise and live in `docs/retention-and-deletion.md`; encryption
> at rest and in transit lives in `docs/data-safety.md`.

## FalkorDB Cloud — verified, and not

Verified against the vendor's primary documentation (owner, 2026-09-13):

| Claim | Status |
|---|---|
| Off-box snapshots: 12-hourly, 7-day retention (Startup & Pro); snapshots deleted after 14 days | **Verified** (vendor docs) |
| Restore creates a **NEW** instance | **Verified** |
| Point-in-time recovery (PITR) | **Not documented → treat as absent** |
| Credentials are **per-user ACL users** (`instances/{id}/users`) | **Verified** — rotation is **per user, not instance/tenant-wide** |
| `GRAPH.BACKUP` / `GRAPH.RESTORE` | **Refuted** — both command pages 404. The vendor's documented graph backup is Redis `DUMP`/`RESTORE`; our own per-graph archive (above) is an independent logical dump, not a vendor command. |
| AOF durability on our tier | **CONTESTED — do not restate as fact.** The vendor's own docs conflict: the tier table lists AOF as **Pro/Enterprise**, while the API schema exposes `AOFPersistenceConfig` (default `everysec`) with availability = **Yes for Startup**. This is to be **settled with FalkorDB support, not inferred** from either page. |

An unverifiable durability promise is **not** re-stated here as fact. Until the
AOF question is settled with the vendor, the 12-hourly snapshot is the
deployment's actual off-box mechanism, and in-box persistence is unverified.
`entrypoint.sh:8-14` states this correctly today and must not regress to
"FalkorDB Cloud = AOF durability".

## Why this document exists

Three statements disagreed about whether the store or the journal was the
durability authority, so the text inherited whatever the nearest comment
believed. The fix is **deletion, not reconciliation**: the three contradicting
journal-authority statements are removed, and no other file in the gate's
contract surfaces carries the claim **in a wording the gate can see**; the
restatements in wordings it is blind to are enumerated under *Open items* — or
named there as unclassified candidates, where a per-site read is still owed
(#9867) — not silently tolerated. The durability-scoped
gate in `tests/test_durability_posture.py` fails the build if a
`log`/`journal`/`jsonl`/`event stream` is bound to `source of truth` — or to
`is [the] truth` — or to `is [the|a|an|our|its|their|your]? durab(le|ility)` —
outside this file. Every bracket here marks an OPTIONAL slot, and the `?` on the
determiner group states it outright: the bare `the log is durable` **is** a hit
(pinned at `test_claim_regex_matches_the_original_defect_forms`), so reading that
bracket as "exactly one determiner" would build a gate that fails open on that
same bare form — the one narrowing the optional group closes. And the `source of truth` family is the
one whose durability side needs NO log subject: `source of truth … durable`
within the window fires on its own, which is how a *source of truth for
durability* claim is caught; the two `is`-predicate families always require the
log subject.

**The gate's roots are the contract surfaces plus `graph-scripts/` (#4308).**
The owner's §6 root list (`tortoise/`, the five docs, README) left the two
runnable `graph-scripts/` scripts outside the scan, and both still asserted the
JSONL was the source of truth. They are *executable* statements —
`add_convergence_evidence.py` writes its research claims into the graph — not
archive records, so the rule binds them: they now carry the reconstruction
framing, and the directory is a scan root so the gate-visible claim cannot
return. Because the gate matches a claim SHAPE inside a 40-char window (below),
the two sentinels are also pinned window-independently
(`test_graph_scripts_sentinels_carry_no_source_of_truth`) — the pre-fix
`add_convergence_evidence.py` residual sat outside that window. Archive
records (`docs/plans/`, `docs/scoping/`, `docs/epics/`) and the test suite's
session-journal vocabulary stay out of scope — the former are point-in-time
records, the latter is a real non-durability claim (the file journal **is** the
source of truth for a test session's created-graph ownership).

**The gate matches a CLAIM SHAPE, not durability claims in general.** It fires on
a `log`/`journal`/`jsonl`/`event stream` bound to `source of truth` / `is [the]
truth` / `is [the|a|an|our|its|their|your]? durab(le|ility)` (the three families
spelled out where the gate's roots are described, above; the determiner group is
optional, so a bare `is durable` fires too, and on the `source of truth` side
the `durab` arm needs no log subject at all); a *mechanism promise* —
e.g. a managed store "provides AOF durability" —
does not match it, and is corrected by hand (`docs/infra-runbook.md` §1 did this
under **#2968**). That seam is not this gate's to close: the general binding from
a written claim to the system it describes is **#5063**.

## Open items

- **#2814 residual** — the preserved set is a **declared** registry, not a
  completeness gate. For a class nobody enrolled, `rebuild_all` captures
  nothing and refuses nothing: the byte-identical unconditional wipe (which
  #2814 does **not** change, by owner decision — the surface belongs to PR
  #2996) destroys it exactly as before. The `unenrolled` list above is
  currently **empty** — every class it has ever named now has a declared
  vehicle — but it stays as the declared home for the next known loss that
  has no carrier.
- **#4641 residual** — within an interrupted-rebuild window a **pending**
  (non-retired) pre-wipe sidecar keeps the leftover `onboarding_snapshot`
  node map and the leftover `onboarding_step_links` pairs, so a mutation made
  after the sidecar was written can be rolled back by the retry: a
  repaired/deleted `decide-completed` edge (#3912) can be re-added, and a
  colliding org's node fields — **every `:OnboardingState` property except
  `org_subject_id`**, which includes the audit-repair stamps
  `decide_completed_removed_at`/`_reason` and
  `status_regressed_at`/`_from`/`_reason` (#3912), so a retry can also revert
  the record that an org was *repaired* — are reverted to their pre-wipe
  values. The node map deliberately keeps the leftover
  rather than field-merging — the alternative would let a self-healed default
  overwrite recovered truth, the harm #4641 removes — so this is the same
  trade already documented for a colliding config key in the **#2814
  residual** above. **One field is excluded**: `org_subject_id`, the
  org-anchor carrier, is taken fresh-wins, because nothing self-heals it and
  the post-restore check compares against the same merged map — so a stale
  leftover anchor would silently destroy a live `onboards` edge and still
  report a clean restore. One further, narrower residual: the anchor edge is
  **derived** from `org_subject_id` rather than captured as its own pair
  section, so a raw graph whose `onboards` edge and `org_subject_id` property
  have DIVERGED is not preserved faithfully — an edge with no matching
  property is not carried, and a property with no edge gets an edge minted.
  Every writer in `tortoise/onboarding/state.py` co-writes both, so this is a
  raw/hand-edited graph only. One divergence of the same kind: the step pair
  stored is `(parent state org_id, step_id)`, so the restore re-keys the
  `:OnboardingStep` node onto its **parent**; a raw graph whose step node's own
  `org_id` diverges from its parent's is therefore re-keyed rather than carried
  verbatim. Every writer co-writes both in one statement
  (`write_completed_step`), and the edge-traversing readers
  (`completed_steps`, `decide_completed_edge_exists`) match through the parent
  edge — but `_prune_orphan_decide_step`, the one reader that keys the step's
  OWN `org_id` with no parent constraint, would no longer find a re-keyed
  diverged step under its original org. (`remove_decide_completed_edge` also
  names the step's `org_id`, but its query constrains the parent state's to the
  same value, so a diverged step was already unmatchable through it; the re-key
  normalizes the step and makes it matchable again.) Like the anchor
  divergence above, this too is a raw/hand-edited graph only. The remedy is
  the same as for #2814: the operator deletes the pending rescue file (never
  the retired, entry-less one).
- **#4641 residual (state-UNKNOWN)** — a rescue file that cannot say whether
  the graph it describes ever had onboarding state reports **UNKNOWN, not
  absent**: it either predates onboarding preservation (carrying no
  `onboarding_snapshot`/`onboarding_step_links` key), carries only ONE of the
  two onboarding sections, or carries this build's own `onboarding_unknown`
  marker inherited from an earlier interrupted rebuild. The restore reports it
  as `onboarding_state_unknown`, an ERROR line, and a gap in `onboarding_gap`,
  mirroring #2814's `legacy_sidecar_no_config_record`. The signal is **carried
  forward** across this run's own sidecar write as a metadata key
  (`onboarding_unknown`), because this build writes both sections (empty), so
  otherwise a second interruption would make the retry read present-but-empty
  keys as "captured and empty" and lose the UNKNOWN. It is still **not
  durable in the graph**: there is no on-graph onboarding-unknown marker,
  because the onboarding state machine has no such property and adding one is
  a state machine change owned by #5048. Once the rescue file is retired,
  `:OnboardingState`'s *absence* cannot be told from *never onboarded* — only
  the log and the returned counts carried the distinction.
- **#4641 residual (the sidecar is caller-supplied)** — the pre-wipe sidecar is
  read from the caller-supplied `--dir` and carries **no provenance binding**
  (no HMAC, no ownership check), so shape validation
  (`_validate_onboarding_entry` / `_validate_onboarding_step_link`) is not a
  forgery boundary: a well-formed planted entry can set arbitrary
  `:OnboardingState` property values (including `status`) and mint a
  `COMPLETED_STEP` edge — exactly as a planted `config_snapshot` can already
  set `:PackInstall`/`:Meta` state (#2814). This is a **declared trust model**,
  not a new class: the sidecar's threat surface is *shape*, and the wipes it
  guards run only on an embedded store or a test graph. Binding the file (an
  HMAC over the payload) is the remedy if that trust model changes.
- **#2814 residual** — within an interrupted-rebuild window a **pending**
  (non-retired) pre-wipe sidecar reverts a **colliding** config key to its
  pre-wipe value, so a config deliberately deleted after the wipe can be
  resurrected by the retry. The remedy is the operator deleting the pending
  rescue file — never the retired, entry-less one. Pinned by
  `test_pending_sidecar_restores_leftover_config_over_a_post_wipe_delete`.
- **#2814 residual** — a pre-preservation (`version: 1`) rescue file carries no
  config record at all, so the state of the graph it describes is **unknown**,
  not "reset". It is reported as
  `reason='legacy_sidecar_no_config_record'` and never as `reset`.
- **#2814 residual** — the sticky `config_reset` marker makes a data-gone graph
  report `count(n) > 0`, so `consistency.py` returns "graph already has nodes —
  no rebuild" and auto-recovery stays suppressed until an operator clears it.
  Safe (it refuses rather than wipes), but a real availability effect; changing
  that gate to exclude bookkeeping nodes is a separate recovery-semantics
  decision, out of #2814's unit. Pinned by
  `test_recover_from_log_refuses_nonempty_graph_with_config`.
- **agent-infra #1344** — `skills/tortoise-rebuild/SKILL.md` (the operator runbook
  the runtime points operators to) states the event log is the source of truth
  and describes `rebuild_all` as only lossy. That file lives in **agent-infra**
  (the tortoise `operations/skills/*` paths are symlinks into it), so it is
  outside this document's gate roots and outside the tortoise repo's diff: the
  four required corrections are tracked there, not silently rewritten here.
- **#2296** — the class-wide durability contract. **Dormant/unowned.** Its
  indicators are contributed into *Authoritative node classes across a rebuild*
  above; it does not create a rival map.
- **#4125** — the pre-#4005 basename-url session `:Source` migration. Its
  durability is **re-derivation, not a record**: the journal is append-only, so
  the migration cannot rewrite the pre-fix lines and no mapping for them exists
  in the journal to fold. The four whole-journal replay engines therefore run
  `tortoise.session_source_migration.reconcile_after_replay` at the end of their
  trailing sweeps, re-deriving the migrated identity from the attribution the
  journal DOES reproduce (a replayed Point's `session_id` + its `extractedFrom`
  edge). Stated here because it is a durability claim: a rebuild of a pre-fix
  journal converges on `session:<id>`. Known residual: the single-record
  `apply()` path has no journal-wide view and does not run it, and on an
  **unmigrated** graph the live store holds the legacy identity a replay would
  converge — run `graph-scripts/4125_migrate_legacy_session_sources.py` (the
  same function, idempotent) to make the two agree.

- **#8544 — the self-hosted off-box copy has a DRIVER** (the residual closed for
  self-host, with one piece explicitly still owed). #2880 — the earlier "no
  off-box copy" defect — is **closed** (consolidated into #5062), and its
  docs-and-recipe-only ruling was **superseded** by the **#8543** owner decision
  (2026-10-13) for durability **parity**: the target is now a step of the
  self-host setup path, and an UNDECIDED target is reported loudly at daemon
  startup (`tortoise/selfhost.py::off_box_backup_state`). #8544 added the
  **execution** half the #8543 lane recorded as missing:
  `tortoise/selfhost_backup.py` arms an in-process driver off the same resolved
  state and, for a COMPLETE target, sweeps `org_selfhost` to the declared store
  on an interval with the read-back-verified logical dump. Declaring is
  therefore no longer inert, and "configured" now means a complete target
  (`R2_*` + `TORTOISE_BACKUP_KEY`) — a partial one is reported UNDECIDED with
  the missing variables named. **Still owed, and named rather than implied: no
  self-hosted archive has been restored end-to-end, so the driver's output is
  verified as a WRITE (ledger read-back) and not as a RECOVERY.** `README.md`
  and `docs/quickstart-selfhosted.md` state the AOF-scoped guarantee and link
  this document.
- **#3895** — the logical dump's edge export *was* unfiltered (fixed by #3921, `_DUMP_REVISION = 2`; `tortoise/hosted_backup.py:387` now restricts edges to the exported node set). #3895 stays open for AC-1's remaining evidence: a fresh drill restoring a real production-sized artifact end-to-end. The one restore drill ever attempted (2026-09-17) failed on exactly this (`9687/10000 linked — dump references missing nodes`); the hosted row above is **not drilled to success** until a real archive restores.
- **#2826 row A2** — the register row recommending the journal be authoritative.
  The #2881 design round (§7) recommends reversing it to store-authoritative.
  This document states the store-authoritative rule the shipped code already
  implements; the row is the owner's to answer.
- **#9867 — five sites (six wordings) the gate is BLIND to, plus the negation
  shape it must never touch. This list is NOT claimed complete.** What the gate
  fires on is a `log`/`journal`/`jsonl`/`event stream` within 40 chars of `source
  of truth` (either order), or of `is [the] truth`, or of
  `is [the|a|an|our|its|their|your]? durab(le|ility)` — the determiner group is
  optional, so the bare `is durable` is a hit. **The `source of truth` family is
  also the one whose durability side needs no log subject**: `source of truth …
  durable` inside the window fires on its own — that is how *the source of truth
  for durability claims* is caught, and a widened pattern that binds `durab` to
  the log subject everywhere would drop it. The two `is`-predicate families do
  require the log subject. Every site below fails that
  SHAPE — and **not** because "store" is a different noun: `is the truth store`
  bound to a `journal` subject *would* match the middle alternation, as measured.
  The blindness comes in three measured forms: *truth* sits with no `is`
  copula (`rebuild retains the truth`, bare `TRUTH`) — and for `appended to the
  truth store` and the `f"(rebuild retains the truth)"` literal at
  `commit_ops.py:1464` there is no log SUBJECT inside the window either (its
  `:1469` sibling does carry `journaled`, which the `journal` alternation matches
  because it has no trailing boundary), so a widening bound to the subject keeps
  missing them; an adverb interrupts the predicate (`is still the
  truth`); or the copula predicates a NOUN and durability survives only inside an
  em-dash gloss (`Is this log a JOURNAL — a durable, replayable truth set`),
  where the determiner slot takes `a` and the pattern needs `durab` next.
  **De-fronting that last one does not fix it — measured: the same sentence with
  `is` in front of `log` is still a miss, and only re-phrasing so that durability
  is the direct predicate matches** — so a widened pattern must handle the gloss
  form, not the word order. (The quotes below are the blind restatements
  themselves, not positive examples quoted as live claims — and the reason is
  **not** that this file cannot match the patterns: it does match them, and it
  must (`test_canonical_doc_is_itself_a_claim_hit` requires this doc to carry the
  authority statement). The reason is that this file is the one path BOTH
  offender legs SKIP by name —
  `test_no_durability_source_of_truth_claim_outside_the_canonical_doc`
  and `test_no_wrapped_durability_claim_anywhere_in_the_scanned_roots` each
  `continue` on `CANONICAL_DOC_REL` before scanning — so a hit written here is
  unscanned and cannot move the repo-wide `0`, which is measured over the
  NON-exempt roots. Two measured caveats keep that honest: the `record_writer.py`
  sentence quoted below is reproduced with a different wrap than the source's,
  so in this file it reads as a line-at-a-time hit; and this very paragraph
  renders the bare form `the log is durable`, which matches too (line-at-a-time,
  and again in the joined scan). Quoting a claim here is safe only because the
  path is unscanned — never because the patterns are silent on it.)
  Measured 2026-10-24 on `92b364e8b` and re-checked on
  the merged base `9296a4e85`, all still live:
  `projection/entities.py` (*Restore verbatim — the journal is still the truth*:
  `still` defeats the predicate); `log.py`'s `EventLog` rubric (*Is this log a
  JOURNAL — a durable, replayable truth set*: the copula predicates `a JOURNAL`
  and durability is an adjective in the gloss, never the predicate);
  `projection/edges.py` (*a recovery write that appended to the truth store*: no
  `is` copula **and** no log subject inside the window — the nearest,
  `journal-owning`, is on the previous line — i.e. form 1 plus a subject-free
  nominal); `commit_ops.py` (*rebuild retains the truth*: contiguous on one source
  line, `f"(rebuild retains the truth)"` at `:1464`, and a miss for form 1 —
  `retains` is not a copula, and this occurrence has no log subject either; the
  adjacent f-string literals split the surrounding SENTENCE, never the phrase,
  which is why the f-string is not the cause);
  `sdk.py` (*the journal — the TRUTH — never* recorded; *the journal (TRUTH)*).
  **The OPPOSITE claim is also present and must stay green** — the gate's
  silence there is correct, not a hole: the `no`/`needs no` truth-store negation
  (`projection/__init__.py`, `mcp_auth.py`, `mcp_server.py`), `__main__.py`'s *A
  SCRATCH journal, not a truth set*, and `projection/__init__.py`'s *a message
  that promised a journal would tell an operator a truth store is bound when
  none is*. **And the `truth store` phrase is mostly NOT this claim**: §17.1's
  *every write goes to the truth store first*, the residency repair's *fetch from
  the truth store (Postgres)*, and `onboarding/state.py`'s *the record is the
  truth store* all name the **record**, whose authority is #9557's — the
  distinction this document draws, not a restatement of the claim it deletes. A
  sweep that reworded those would damage it. **A green gate run therefore does
  not mean no restatement: it means none in the gate's wording.** **Not fixed
  here, deliberately** — the sweep is #9867's, not this entry's — and not a blind
  sweep either: `tortoise/`
  also uses *truth* for the legitimate replay-ORDER axis (*the derived store must
  never lead the truth*, §17.1), which the rule above does not forbid, so the
  widened pattern and the per-site reword have to land as ONE change or the
  pattern reds a correct sentence. #9867 carries the candidates that need a
  per-site read before they can be called restatements: `record_writer.py`'s *a
  per-record source of truth already exists — the append-only journal*, which
  the gate WOULD match once the paragraph is joined (`source of truth` →
  `journal` is 34 characters) and misses only because the wrapped scan
  deliberately excludes that family and the line break puts `exists — the
  append-only journal` on the next line — so this is the join-SCOPE hole, not a
  pattern hole, and it is the ONLY site here whose answer a widened JOIN
  changes. The one other candidate that looks like a wrap is `sdk.py`'s *the
  journaled payload is the whole truth of this write*: it misses for the
  PREDICATE (`is the whole truth`, not `is [the] truth`), and joining it would
  not change that — the same reading applies to it with the break removed.
