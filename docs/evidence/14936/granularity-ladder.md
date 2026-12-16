---
title: Granularity relevance ladder — 150 classified candidate items from three sources
type: evidence
domain: platform
doc_status: draft
created: 2026-12-01
ownedBy: epistemic-team
aboutObjects: "#14936, extractor granularity contract, source profiles"
aboutSubjects: tortoise-extractor
governingAgreement: "#14936"
---

# Granularity relevance ladder — step 1 of #14936

This is the artifact the owner reviews **before** any eval is built or any prompt is edited. It
classifies 150 candidate facts and relationships, harvested from **three real sources of different
shape**, on a five-lane relevance ladder. Nothing downstream exists yet: no scatter harness, no
context-size run, no profile system, no prompt edit.

## The three sources

| shorthand | path | shape | what its operating model looks like |
|---|---|---|---|
| **S1** | `product/2026-07-10-agent-coordination-layer-plan.md` | **strategy / product plan** — an epic plan with personas, journeys, workflows and schemas | an operating model stated as *actors, process steps, escalation ladders and thresholds* |
| **S2** | `docs/architecture/STORAGE-ARCHITECTURE.md` | **architecture doc** — decisions, measurements, invariants, placements | an operating model stated as *owner decisions with their measurements and the constraints that follow* |
| **S3** | `docs/plans/2026-11-15-state-lifecycle-and-pipelines.md` | **plan / decision doc** — a target model with recorded reversals | an operating model stated as *rules, distinctions, and the reasons a simplification was refused* |

## Lane distribution

| lane | count | share |
|---|---|---|
| **A — definitely keep** | 65 | 43.3 % |
| **B — probably keep** | 26 | 17.3 % |
| **C — unsure** | 42 | **28.0 %** |
| **D — probably drop** | 10 | 6.7 % |
| **E — definitely drop** | 7 | 4.7 % |
| **total** | **150** | 100 % |

Per source: **S1 = 45** rows, #1–45 (A 17 · B 8 · C 13 · D 4 · E 3) · **S2 = 58** rows, #46–103
(A 30 · B 10 · C 15 · D 1 · E 2) · **S3 = 47** rows, #104–150 (A 18 · B 8 · C 14 · D 5 · E 2).
C's share by source: 28.9 % / 25.9 % / 29.8 %.

> **These counts are derived from the rows, not asserted.** Recount every figure above (total, lanes, per-source
> split, C-share) with:
>
> ```bash
> python3 - <<'EOF'
> import collections
> rows=[[c.strip() for c in l.strip().strip('|').split('|')] for l in open('docs/evidence/14936/granularity-ladder.md')]
> rows=[r for r in rows if len(r)==6 and r[0].isdigit()]
> n=len(rows); lanes=collections.Counter(r[3] for r in rows)
> print('total', n, {k:lanes[k] for k in 'ABCDE'})
> print('lanes', {k:round(100*lanes[k]/n,1) for k in 'ABCDE'})
> for name,(lo,hi) in {'S1':(1,45),'S2':(46,103),'S3':(104,150)}.items():
>     b=[r for r in rows if lo<=int(r[0])<=hi]; c=collections.Counter(r[3] for r in b)
>     print(name,'n=',len(b),{k:c[k] for k in 'ABCDE'},'C=%.1f%%'%(100*c['C']/len(b)))
> EOF
> ````

⚠️ **The A share is high and the D/E share is very low, and that is a property of these sources, not of
the ladder.** All three are decision- and process-dense documents. A coding-session source would invert
the distribution with E dominating — which is precisely the mismatch #14936 names: the session
granularity contract is tuned for the shape these three are not.

## Three split-process cases, listed half by half

Each is **one process whose halves sit in different sections**. This is the shape the scatter test must
eventually ask about, and it is why each half is its own row. Rows carry the marker in their `#` cell:
`P1a/P1b/P1c`, `P2a/P2b/P2c`, `P3a/P3b/P3c`.

- **P1 — crash handling** (S1): the *precedence rule* is in §2 (Agent State Model) · the *reassignment
  step and timer cancellation* is in §2 and §3 WF-3 · the *recovery limit* ("crash is terminal until
  restart, no auto-recovery") appears in §6.8 alone, two sections away from the rule it bounds.
- **P2 — stuck escalation** (S1): the *trigger and the ping ladder* is §3 WF-2 · the *terminal condition
  and its 168 h threshold, plus a fast-forward-on-restart property* is §6.7 · the *same terminal
  condition restated differently* (24 h re-escalation, 7-day auto-close) is §2's UJ-2 edge cases. Row
  #27 is that restatement, and it is a C on purpose: whether it is one fact or three is the question.
- **P3 — the vector relocation decision** (S2): the *ruling and its split clause* heads the document at
  §2.0 · the *analysis, options and per-label argument* is §12.1c, ~1,000 lines later · the *sequencing
  constraint* ("record first, graph removal second, never the same release") is §14.3, a further
  ~1,000 lines on. No single section states the decision whole.

---

## Source 1 — `product/2026-07-10-agent-coordination-layer-plan.md` (S1)

| # | source | item | lane | why | likely kind |
|---|---|---|---|---|---|
| 1 | S1 §2 | The bridge is split three ways: SlackRouter (@mention routing and channel posting), HealthMonitor (process health, sole writer of session state) and Coordinator (reads GitHub and `/status`, escalates, never spawns). | A | actor/responsibility partition — the spine of the operating model | `agent-ops:rule` |
| 2 | S1 §2, §3 | The Coordinator never spawns an agent; it posts a Slack message and each agent's own trigger spawns it on the @mention, which is what keeps every non-coordinator agent trigger-based. | A | a structural decision stated with its reason | `agent-ops:rule` |
| 3 | P1a · S1 §2 | Crash detection overrides all other agent states. | A | precedence rule | `agent-ops:rule` |
| 4 | P1b · S1 §2 | On a crash all of the agent's in-flight issues are marked unassigned, its pending stuck-detection timers are cancelled, and coordinator reassignment takes precedence over stuck escalation. | A | process step, and its ordering against a competing process | `agent-ops:rule` |
| 5 | P1c · S1 §6.8 | On agent restart the failure counter resets, and a crash is terminal until restart — there is no auto-recovery. | A | a limit on the process, stated once and far from the rule it bounds | `agent-ops:rule` |
| 6 | P2a · S1 §3 WF-2 | Stuck detection fires when now − `last_activity_at` exceeds STUCK_DETECTION_SECONDS and the agent is neither `paused` nor `crashed`. | A | a process trigger with its exclusions | `agent-ops:rule` |
| 7 | S1 §3 WF-2 | Escalation is a three-stage ping ladder (direct @mention, second ping, then @channel), one stage per stuck interval. | A | process | `agent-ops:rule` |
| 8 | S1 §3 WF-2 | An activity-first check runs before every escalation: if activity arrived since the last cycle the ping counter resets instead of advancing. | A | a rule that suppresses a process — exactly what an over-filtering contract would drop | `agent-ops:rule` |
| 9 | P2b · S1 §6.7 | An initiative pending past 168 h (one week) with no human response is auto-closed as stale, and on restart the coordinator fast-forwards any overdue escalation immediately. | A | the terminal condition, plus a restart property stated only here | `agent-ops:rule` |
| 10 | S1 §2 UJ-7 | The human gate is one-way: once an initiative is approved, changing your mind requires explicitly killing it. | A | constraint | `agent-ops:rule` |
| 11 | S1 §6.7 | Only a human may kill an initiative — the coordinator validates the Slack sender and rejects an agent's kill command. | A | permission rule | `agent-ops:rule` |
| 12 | S1 §2 UJ-6 | Killing an initiative closes only its OPEN child issues; already-merged ones stay. | A | rule with a stated exception | `agent-ops:rule` |
| 13 | S1 §3, §4.3 | Coordinator state lives in one JSON file written atomically (temp file → rename) by the coordinator alone, and agents never write to it. | A | constraint that makes the concurrency model safe | `agent-ops:rule` |
| 14 | S1 §5.6 | Failures are isolated per service: with GitHub down the Slack checks still run; with `/status` down stuck detection and reassignment are skipped entirely while agents keep working. | A | degradation rule — what makes a partial outage survivable | `agent-ops:rule` |
| 15 | S1 §8.2 | Routing is rule-based rather than LLM-based, chosen for determinism and to avoid the coordination-failure category. | A | decision with reasoning | `core:decision` |
| 16 | S1 §8.3 | Go/no-go after Phase 1 requires throughput ≥ baseline and drop rate ≤ 50 % of baseline, and BOTH must fail to pause. | A | a rule carrying a threshold and a conjunction | `core:target` |
| 17 | S1 §4.1 | The strategist boundary forbids closing issues without human approval, while the PM boundary forbids deciding what to build. | A | constraint per actor — the "MUST NOT" tier of the operating model | `agent-ops:rule` |
| 18 | S1 §4.1 | Roles are templates rather than named agents: one CMO template is instantiated per team and only team config (channel, project, humans) differs. | B | narrower, but it decides how a new team is onboarded | `agent-ops:rule` |
| 19 | S1 §6.6 | An agent writes `agent_state` at exactly four points — spawn (working), gate entry (paused), gate exit (working), completion (idle) — and never writes `health_state`. | B | narrower contract with a prohibition | `agent-ops:rule` |
| 20 | S1 §3 WF-8 | Initiatives are referenced by GitHub issue number, not by name (`@coordinator kill initiative #123`). | B | narrower, but it fixes a future interface | `agent-ops:rule` |
| 21 | S1 §3 | The coordinator compares timestamps on its monotonic clock with a +30 s fudge to absorb NTP drift. | B | narrower, and it is a correctness constraint | `agent-ops:rule` |
| 22 | S1 §3 WF-5 | The queue is capped at 20 messages per agent role, dropping the oldest with a notice, and identical messages from one user within 5 minutes are deduplicated. | B | narrower | `agent-ops:rule` |
| 23 | S1 §4.4 | GitHub Projects v2 custom fields must be pre-created in the UI because the API cannot create them. | B | narrower, and it constrains the implementation | `agent-ops:rule` |
| 24 | S1 §6.8 | Health checks poll the agent PID with `kill(pid, 0)` every 5 s, and three consecutive failures mark the agent crashed. | B | narrower, but it is the trigger for P1 | `agent-ops:rule` |
| 25 | S1 §8.2 | Localhost-only auth is a Phase-1 decision justified by same-host deployment adding no new attack surface. | B | narrower, and it lapses in Phase 2 | `core:decision` |
| 26 | S1 §2 | `paused` is an agent state (in session, awaiting a human gate) while `pending` lives on the initiative registry and is not an agent state at all. | C | boundary between two state vocabularies — a distinction, or schema trivia? | `core:statement` |
| 27 | P2c · S1 §2 UJ-2 | After the @channel escalation an issue re-escalates every 24 h and auto-closes after 7 days with no human response. | C | the same rule restated in a journey map — a granularity-match case: one fact, or two? | `agent-ops:rule` |
| 28 | S1 §3 WF-7 | The approval ladder is wall-clock based (>24 h ping, >72 h @channel, >168 h auto-close) and survives a coordinator restart. | C | a near-duplicate of the issue ladder in a different process — merge or keep both? | `agent-ops:rule` |
| 29 | S1 §5.8 | Near-simultaneous @mentions to one agent role can spawn duplicate sessions; dedup is `thread_ts`-keyed so channel-level dispatches bypass it, and the accepted Phase-1 answer is self-correction. | C | boundary — a known limitation with an accepted cost: operating constraint, or review chatter? | `dev:risk` |
| 30 | S1 §4.1 | `domains: []` and `trigger_on: null` encode that the coordinator is domain-agnostic and not mention-triggered. | C | boundary — is an encoding of a fact the fact itself, or schema trivia? | — |
| 31 | S1 §4.1 | The plan extends the canonical subjects schema with coordinator-specific fields additively, so the existing fields still conform. | C | boundary — architecture constraint, or a note about our own process? | — |
| 32 | S1 §6.5 | A Kanban card's Role and Domain are derived from the assignee's `github_login` through a four-step chain (webhook → subjects YAML match → role slug → display name), with an unmatched login leaving the field unset. | C | boundary — a procedure written as a fact; does the operating model want the chain or the rule? | `agent-ops:rule` |
| 33 | S1 §2 | A roster of seven personas (one human overseer, one coordinator, five trigger-based agent templates). | C | boundary — a roster of actors: one operating-model fact, or seven rows that should be split? | — |
| 34 | S1 §4 | "Substep 3 (Prototype) skipped — no GUI." | C | boundary — a scoping decision with a reason, but no lasting consequence | — |
| 35 | S1 §8.3 | The "fractal pairs fail (25 %)" risk is rated Low and mitigated only by "Phase 1 validates the pattern". | C | boundary — a risk with a speculative mitigation: keep as a constraint, or drop as unactionable? | `dev:risk` |
| 36 | S1 §3 | Activity detection is engineered to stay under 5 API calls per cycle regardless of issue count, by a bulk GitHub `since` query plus one Slack `conversations.history` call per team instead of 3×N calls. | C | boundary — an engineering target inside a process definition | `core:target` |
| 37 | S1 §6.7 | Gate detection is coordinator-cycle emoji-reaction scanning rather than a Slack Events subscription, chosen to avoid subscription complexity in Phase 1. | C | boundary — a decision whose reason is phase scoping, not the system | `core:decision` |
| 38 | S1 §3, §4.3 | Agent state has one home — the bridge `/status` — and the coordinator's state file is a persistence layer, not a copy of agent state. | C | near-duplicate of #13 from the other direction — the same rule stated twice | `agent-ops:rule` |
| 39 | S1 §6.5 | Kanban population debounces 5 s and batches into one GraphQL mutation capped at 50 items. | D | true, but too granular to change a decision | — |
| 40 | S1 §9 | The work decomposition is 15 issues across 4 phases in 6 parallel groups, and the plan declares itself MECE CLEAN. | D | bookkeeping about the plan, not the operating model | — |
| 41 | S1 §4.1 | The epistemic-team is not yet registered in `ONTOLOGY.md` §1.1, so team registration is filed as a dependency pre-check before Phase 3. | D | planning residue — a status that will not survive the plan | — |
| 42 | S1 header | The complexity ratings line: "Architecture: Very High · Ontology: Medium · UX: Low · Accessibility: Low". | D | a rating of our own planning artefact | — |
| 43 | S1 §1 | The detailed E2E suite is 25 tests, 16 fleshed out and 9 summarised. | E | a count about the document, not a fact about the world | — |
| 44 | S1 §5.1 | The component topology drawn as an ASCII box diagram. | E | formatting | — |
| 45 | S1 header | The status header ("Status: Planning (Substep 4: Data Model) · Align ✅ → Research ✅ → Scope ✅ → Plan (in progress)"). | E | version/phase history | — |

## Source 2 — `docs/architecture/STORAGE-ARCHITECTURE.md` (S2)

| # | source | item | lane | why | likely kind |
|---|---|---|---|---|---|
| 46 | P3a · S2 §2.0 | Postgres is the system of record for every layer and FalkorDB is a derived hot cache (owner, 2026-10-08). | A | the governing decision of the whole document | `core:decision` |
| 47 | S2 §3 | The one exception to Postgres authority is the EP scalars (`ep_alpha`, `ep_beta`, `confidence`, `posterior_*`, `baseline_*`), which are recomputed and never stored as authority. | A | a rule with an explicitly named exception | `core:rule` |
| 48 | S2 §0 | Storage is billed in MB/GB as both the cost input and the customer-facing unit, retiring the node as the customer-facing unit. | A | decision | `core:decision` |
| 49 | S2 §0 | Exceeding the storage allowance is purchased overage bought with prepaid credits rather than a postpaid cap, and the owner's stated reason is cashflow. | A | decision with reasoning | `core:decision` |
| 50 | S2 §0 | What removes the permanent-refusal state is the purchase path, not the unit: a byte allowance without overage refuses exactly as the node cap did. | A | cause-effect a reader would otherwise get backwards | `core:statement` |
| 51 | S2 §0 | The quota predicate counts 24,978 nodes against 89,701 resident — a 3.59× divergence — so a per-node figure quoted without its base is wrong. | A | a measurement whose *denominator* is the constraint | `core:observation` |
| 52 | S2 §2.1 | On hosted FalkorDB there is no such thing as an idle tenant: cost is provisioned memory, there is no per-graph eviction on Cloud, and only `GRAPH.DELETE` removes a graph. | A | the finding the entire cost model rests on | `core:observation` |
| 53 | S2 §2.1 | Per-graph eviction exists only in FalkorDB Enterprise (self-managed), which is the strongest argument for self-hosting the cache. | A | relationship: finding → recommendation | `core:statement` |
| 54 | S2 §2.1 | `GRAPH.MEMORY USAGE` is blind to the HNSW vector index — measured 8.5×–21.7× under-report on the index share and ~2× on the total. | A | cause-effect that changes how a figure may be used | `core:observation` |
| 55 | S2 §2.1 | The meter's reading is a cap input as a lower bound only up to its sampling error, so the allowance gate warns at the tier window and hard-refuses a write only at 1.5×. | A | a rule derived from an instrument's limits | `core:rule` |
| 56 | S2 §2.1 | The gate must never refuse a paying tenant over our own bookkeeping state, so an absent reading is served at 0 MB rather than refused — and the default-deny is repaid with a signal (a throttled ERROR, a counter, a durable incident). | A | decision with reasoning, where the reasoning is a policy | `core:decision` |
| 57 | S2 §2.2 | Volume is the biggest single lever on the bill and it is ours to fix: 45 MB of indices, 51.6 MB of embeddings and 16 MB of text over a graph that is 62 % junk entities. | A | cause-effect plus the measurement that locates the lever | `core:observation` |
| 58 | S2 §2.2 | On FalkorDB cost IS proportional to total data, and there is no "unread data costs nothing" escape, because everything is in RAM. | A | constraint | `core:statement` |
| 59 | S2 §3 | The truth test is per-write, not per-class: TRUTH is a derivation root nothing else can reconstruct, DERIVED is reconstructible by replaying the journal. | A | the load-bearing definition, and it was proved by counterexample | `core:rule` |
| 60 | S2 §3 | `Point`s must be mutable because every extractor improvement is a re-reading, and if Points were truth you could never re-extract. | A | cause-effect that justifies a whole layer's mutability | `core:statement` |
| 61 | S2 §3 | Journal the non-reconstructible decision output; recompute only pure functions of journalled material. | A | rule | `core:rule` |
| 62 | S2 §3 | The embedding must be journalled rather than recomputed, because a re-embed is a re-run and not a replay, so a replay after a model revision would produce a different graph. | A | decision with reasoning | `core:decision` |
| 63 | S2 §8 | Every claim is a single logical `Point`, because you cannot NAND or IMPL a paragraph nor modulate the relevance of a bundle. | A | constraint that bounds how far volume reduction may go | `core:rule` |
| 64 | S2 §8 | De-duplication and noise-discard are permitted; aggregation is forbidden. | A | rule | `core:rule` |
| 65 | S2 §9.1 | The S1 narrative lives in Postgres as text with its raw transcript — not in the graph and not a `Point` — because it has no confidence and takes part in no operator. | A | decision with reasoning | `core:decision` |
| 66 | S2 §4 | Tenancy is one shared Postgres database with rows scoped by tenant, because one Supabase project per team carries its own $10–60/month compute charge before any data is stored. | A | decision with reasoning | `core:decision` |
| 67 | S2 §4 | Row-level security alone leaves ONE index over all tenants, because the tenant predicate is a policy-injected value rather than a plan-time constant, so the planner cannot prune. | A | cause-effect behind an index-shape decision | `core:statement` |
| 68 | S2 §11 | The connection layer is the product and it is kept; the cost is solved by where it is stored, never by making it smaller or deriving it away. | A | owner ruling with reasoning | `core:decision` |
| 69 | S2 §11.5 | The fan-out cap is 200 — the comparable's proven value, above the worst measured hub of 123 — so it binds nothing and cannot lose data, and it must not be lowered to "reduce nodes". | A | decision with reasoning, plus the move it forbids | `core:decision` |
| 70 | S2 §12.2 | A class is not a valid unit for "what gets an embedding" — the valid unit is the TEXT, and a row earns a vector if its embedded text carries meaning its identifiers do not. | A | rule, derived from a counterexample | `core:rule` |
| 71 | S2 §12.1c | What is genuinely lost by the vector split is single-query hybrid search: similarity ranking plus graph state becomes two queries joined by id on a top-k set. | A | consequence, honestly named | `core:statement` |
| 72 | S2 §12.1d | Our whole retrieval layer runs in single-digit milliseconds (vector search k=10 at 2.74 ms against a 1.49 ms network floor), so latency is not a constraint. | A | measurement that closes a question | `core:observation` |
| 73 | S2 §2.0 | The migration window is before the first customer, because migration cost scales with customer count. | A | a constraint that sets a deadline for a reason other than urgency | `core:decision` |
| 74 | P3b · S2 §12.1c | FalkorDB charges per (label, property), so indexing the four unindexed served labels would mean five resident HNSW indexes against one filtered Postgres index. | A | cause-effect that strengthens the decision | `core:observation` |
| 75 | P3c · S2 §14.3 | `:Object` and `:Subject` embeddings are kept and no pass may remove or stop writing them; the graph copy may go only once the record holds AND indexes that label — record first, graph removal second, never in the same release. | A | decision with a sequencing constraint | `core:decision` |
| 76 | S2 §3 | FalkorDB is never the authority: deleting it loses nothing recoverable from Postgres. | B | narrower consequence, worth keeping as a guarantee | `core:statement` |
| 77 | S2 §2.1 | `GRAPH.MEMORY USAGE` is a sampling-based estimate, not an exact allocation. | B | narrower instrument fact | `core:observation` |
| 78 | S2 §4 | `PARTITION BY tenant` stays flat to T=500 (6.362 → 1.789 → 6.863 ms at T = 10/100/500), so per-tenant partitioning is a measured alternative rather than the decision. | B | narrower measurement | `core:observation` |
| 79 | S2 §6 | A storage migration presented as a 100× fix would be comparing one cost line against another. | B | narrower framing rule | `core:statement` |
| 80 | S2 §9.1 | The graph cost of a captured session follows which home the write chose: 8,052 → 801 bytes per turn, with zero turn nodes and no node carrying a turn's text. | B | narrower measurement proving the rule | `core:observation` |
| 81 | S2 §12.1 | A vector is pointer-sized — 1.5 KB — whatever the text it came from says. | B | narrower | `core:observation` |
| 82 | S2 §12.1 | `pgvector`'s HNSW index need not fit in memory; it is page-cached, so a cold index is slower and never wrong. | B | narrower | `core:statement` |
| 83 | S2 §2.0 | The hybrid does not drop the graph engine and does not settle the provider question — it moves who is authoritative, not which Postgres vendor. | B | narrower scoping of a decision | `core:statement` |
| 84 | S2 §9.1 | A turn row declares `cache_tier = 'record_only'`, and the projection skips such rows and any edge incident to one, so the tier is in the data rather than in a reader's predicate. | B | narrower mechanism | `core:rule` |
| 85 | S2 §9.1 | The narrative has no node property either: `sum(size(n.story_arc))` measures 0 bytes on the commit path while `public.session_narrative` holds the same 167 characters. | B | narrower | `core:observation` |
| 86 | S2 §2.1 | The 1.5× refusal margin is a DECLARED margin, not a measured error. | C | boundary — a self-critical caveat: durable constraint, or review-cycle residue about our own prose? | `core:statement` |
| 87 | S2 §3 | `Source.updatedAt` is set ON MATCH and `Source.reliability` is a derived cache written onto the node, so "append-only" is false as a class-level test. | C | boundary — a counterexample that is also a code detail | `core:statement` |
| 88 | S2 §3 | Stripping the embedding from the journal-derived snapshot with the comment "the replay re-derives it" is the defect that ruling corrects. | C | boundary — a defect report wearing a rule's clothes | `dev:bug` |
| 89 | S2 §3 | A journal entry saying "a point was created" with only an id regenerates nothing. | C | boundary — a rhetorical restatement of the journalling rule | `core:statement` |
| 90 | S2 §5.2 | The vector's journal encoding (JSON decimal text) costs ~4× base64 of the same float32 information; the float32 half was taken and the base64 half still needs its own decision. | C | boundary — a measurement, a partial follow-through and a pending decision in one sentence | `core:observation` |
| 91 | S2 §7 | Whether state-value query patterns are structural or semantic is open, and if they are semantic the "no embedding" clause does not hold. | C | boundary — an open question carried inside a decision | `core:hypothesis` |
| 92 | S2 §9.2 | PROV has no `Source` class — in PROV source is a relation, not a type — so our class-based `Source` is a deliberate deviation. | C | boundary — is a recorded deviation a constraint on future modelling, or background? | `core:statement` |
| 93 | S2 §11.4 | The "keep entity links near-bare" rule is in tension with shipped code — #1370 puts the binding `confidence` on the link — and whether the exception should stand is an unrecorded design decision. | C | boundary — a recorded tension with an unresolved decision inside it | `dev:technicalDebt` |
| 94 | S2 §7 | A zero `Object` count on any one graph is contextual, not a finding, because other graphs hold Objects. | C | boundary — a measurement caveat: keep the reasoning or the number? | `core:statement` |
| 95 | S2 §3 | `rebuild_all` performs an unconditional wipe plus journal-only replay, i.e. the code treats an incomplete log as the authority. | C | boundary — known defect: durable constraint, or a report that will age out? | `dev:bug` |
| 96 | S2 §3 | Two journal entries (`SessionNarrated`, `TurnsRecorded`) may replay to no graph node, and this is declared in `_NO_PROJECTION_FOLD` rather than silently skipped. | C | boundary — an implementation detail that is also a rule about exceptions | `core:rule` |
| 97 | S2 §9.1 | Every deny of the narrative is by the exact key `story_arc`; a different spelling lands as any unknown key does, and that is #228's contract. | C | boundary — one clause narrowing a rule to a single identifier | `core:rule` |
| 98 | S2 §11.1 | The property census is a detector and not a proof of absence, and its gap list is stated rather than implied. | C | boundary — instrument honesty: constraint on a claim, or meta-commentary? | `core:statement` |
| 99 | S2 §3 | The current JSONL cannot do the atomic write because it is a file outside the store's transaction, which is a further reason the Postgres target matters. | C | boundary — a statement about a transient implementation supporting a durable decision | `core:statement` |
| 100 | S2 §12.1c | The options table ranks "vectors stay in the graph", "vectors move to pgvector" and "a dedicated vector store" on RAM, latency and cost. | C | boundary — the decision's own argument, while the decision is stated elsewhere | `core:decision` |
| 101 | S2 §0 | The "ONE WORD, TWO PRODUCTS" box warns that "Supabase" means one of three things in this document, after the owner asked "why both Postgres and Supabase?". | D | a disambiguation of our own prose — the underlying fact (one database) is captured at #46 | — |
| 102 | S2 §0 | Every `file.py:NNNN` citation is pinned to commit `c79ba1cf2`, and the symbol name is authoritative while the line number is a convenience. | E | revision-history bookkeeping | — |
| 103 | S2 §0 | The `Related:` line lists #7869, #5086, #5089, #5090, #3885, #3998 and fourteen further issues. | E | navigation index | — |

## Source 3 — `docs/plans/2026-11-15-state-lifecycle-and-pipelines.md` (S3)

| # | source | item | lane | why | likely kind |
|---|---|---|---|---|---|
| 104 | S3 §2 | Everything that looked like "status" answers one of exactly three questions — lifecycle, position, achievement — and each gets exactly one state field. | A | the model's spine, stated as a partition | `core:rule` |
| 105 | S3 §2 | Lifecycle and position are separate axes because they change for different reasons, so mixing them would let a routine progress update silently retire a commitment. | A | cause-effect that justifies the split | `core:statement` |
| 106 | S3 §2 | There is no fourth question and no visibility axis: whether an ended record is shown is an option on the call, not a property of the record — and making it a fourth axis would be more machinery for less. | A | decision with reasoning | `core:decision` |
| 107 | S3 §2 | A goal can be `live` and `unmet` at the same time, which is the proof that lifecycle and achievement are different questions. | A | argument by counterexample | `core:statement` |
| 108 | S3 §3 | Every knowledge kind — Point, Object, Subject and Source — carries one lifecycle word from a closed set of four: `draft`, `live`, `deprecated`, `superseded`. | A | rule | `core:rule` |
| 109 | S3 §3 | `superseded` names its successor, and if nothing replaced it the word is `deprecated` — that single rule carries the meaning of the set. | A | rule | `core:rule` |
| 110 | S3 §3.1 | Verbs are not words: several verbs land on the same word, which keeps the vocabulary small without losing the distinction in what happened. | A | principle | `core:rule` |
| 111 | S3 §3.2 | `archived` is two intentions wearing one word — "this ended" versus "do not show me this" — and the model makes the writer say which they meant. | A | decision with reasoning; also the diagnosis of a collision | `core:decision` |
| 112 | S3 §4.1 | Because a stage's NAME is the most customisable thing in the system, the meaning lives in the slot and the name in the label, so a pack can rename everything without breaking a single reader. | A | cause-effect — the design's central argument | `core:rationale` |
| 113 | S3 §4.3 | A goal's outcome is not a stage because an achievement must be revocable by a routine measurement and an ending must not be revoked by one. | A | decision with its mechanical reason | `core:decision` |
| 114 | S3 §6 | One shared predicate answers "is this still served as current?" from the lifecycle word and the position axis, and NO reader may re-spell it. | A | rule | `core:rule` |
| 115 | S3 §6 | `isClosed` is the durable half: a slot reclassification cannot resurrect a closed object, and an object closed with no resolvable stage stays closed. | A | rule | `core:rule` |
| 116 | S3 §6 | A filter is wrong when it disagrees with the state, not when it differs from another filter. | A | rule | `core:rule` |
| 117 | S3 §6 | A legacy word leaves the write vocabulary before it leaves the readers, so the net stays wider than the door. | A | rule | `core:rule` |
| 118 | S3 §8 | Events have no lifecycle: an event is a dated fact and a later event does not rewrite an earlier one, so a thing that has not happened yet is a plan rather than an event. | A | rule with its exclusion | `core:rule` |
| 119 | S3 §3, §8 | A pack's own status words are not refused — they move axis and become that kind's pipeline stages, so `prospective`, `invested` and `written-off` become funnel stages. | A | decision, and it is a recorded departure | `core:decision` |
| 120 | S3 §8 | Neither closing connector fold may write a lifecycle ending, because a `deprecated` ending is final and a closed issue has no successor — so both land on a terminal stage that `github.issue.reopened` can clear. | A | decision with reasoning | `core:decision` |
| 121 | S3 §7 | Hiding is a reader's filter, so the record keeps the word that says why it ended and nothing is erased to achieve invisibility. | A | guarantee, stated as a rule | `core:rule` |
| 122 | S3 §4 | A pipeline is a short ordered list of stages, each declaring `id`, `label`, `order`, `slot` and — on a terminal stage only — `outcome`. | B | narrower shape definition | `core:rule` |
| 123 | S3 §4 | The slot is the field that carries the meaning, and it is already shipped in `tortoise/pipeline.py` (#2792), so this document restates rather than introduces it. | B | narrower | `core:statement` |
| 124 | S3 §5 | `supersededBy` and `supersededAt` are bound to `status` rather than `goalState`, and are gated to Object and Subject because a Point names its successor by the `CORRECTS` edge. | B | narrower | `core:rule` |
| 125 | S3 §5 | `guideline` leaves `goalState` because whether a goal is directional is a question about priority, not about outcome. | B | narrower | `core:decision` |
| 126 | S3 §6 | Extending the predicate is small because the implementation and its seam already exist, but it is not one function: the Python mirror's call sites across ten modules must each fetch the stage they now have to answer with. | B | narrower, and it is the honest size of the change | `core:statement` |
| 127 | S3 §6 | `pipelineSlot` is read by no module but `pipeline.py` today. | B | narrower | `core:observation` |
| 128 | S3 §8 | A kind declaring `folds` without `statuses` is refused today and a fold target must be a member of that list, so every pack fold needs a stage target in the same change. | B | narrower, and it constrains a migration | `core:rule` |
| 129 | S3 §8 | A word with no reader is not added: this model introduces no new word and removes five. | B | narrower | `core:rule` |
| 130 | S3 §5 | `abandoned` is `deprecated` for a goal under another name, and `superseded` keeps its spelling on both axes because it means the same thing on each. | C | boundary — a synonym rule: is this a rule, or a note about two spellings? | `core:rule` |
| 131 | S3 §5 | The model refuses a write where `status` and `goalState` disagree about whether a goal ended, in either direction. | C | boundary — a validation rule whose need is a live defect (#132) rather than a principle | `core:rule` |
| 132 | S3 §5 | Nothing cross-checks the two fields today, so a goal written `goalState='abandoned'` with `status='live'` is retired to invalidation and current to every reader. | C | boundary — a live defect with its exact shape: finding, or operating constraint? | `dev:bug` |
| 133 | S3 preamble, §8 | The partial reversal of a recorded position is carried as an `OVERRIDES` line rather than as compliance, and it awaits the owner's exact-text approval of the `ONTOLOGY.md` text. | C | boundary — a governance note: operating fact, or process that will age out? | `core:statement` |
| 134 | S3 preamble | `docs/ONTOLOGY.md` §4.3 read "a retirement with no successor is `archived`" and v3.36 replaced it with `deprecated` plus the `archived` write synonym. | C | boundary — a decision-reversal record: the reasoning is keep-worthy, the version history is not | `core:statement` |
| 135 | S3 §1 | Nine declarations across our packs use thirty distinct words, and a count of declarations overstates the number of distinct answers. | C | boundary — a datum whose bearing on a future decision is unclear | `core:observation` |
| 136 | S3 §1 | Four modules still hand-write the narrower "not retracted" filter and therefore still serve superseded, archived and outdated rows. | C | boundary — a finding that is also a standing constraint on readers | `dev:bug` |
| 137 | S3 §6 | A hand-written subset is how `outdated` was omitted from three reader filters and a superseded claim was served as the current statement. | C | boundary — the incident behind the rule, not the rule | `dev:incident` |
| 138 | S3 §3 | A Source has no successor route, so `superseded` is unavailable to it until a carrier exists and a Source ends by `deprecated`. | C | boundary — a constraint whose mechanism is code, and which will change when the carrier lands | `core:rule` |
| 139 | S3 §5 | The words are declared per-kind and per-pack, and a single shared list is foreclosed because a shared `OBJECT_STATUS_VALUES` would refuse real words and narrow the door. | C | boundary — a constraint recorded in code, kept by this model while narrowing it elsewhere | `core:rule` |
| 140 | S3 §3.1 | A cancelled plan whose pipeline declares a terminal stage for cancellation ends on the position axis, not by the word, and the reason not to write both is reversibility rather than determinism. | C | boundary — a narrow interaction between the two axes | `core:decision` |
| 141 | S3 §10 | The model in one paragraph. | C | boundary — a summary: useful to a reader, and it duplicates thirty rows above — the duplicate-heading case in vivo | — |
| 142 | S3 §7 | The guarantees table lists seven guarantees, each with a "why it follows" column. | C | boundary — the guarantees are A material, the table form is not: is the row the guarantee or its justification? | — |
| 143 | S3 §3.1 | `invalidate_point` is a replace verb wearing the bookkeeping word's name and lands on `superseded`, while `retract_point` takes no successor and lands on `deprecated`. | C | boundary — a naming fact about two verbs | `core:statement` |
| 144 | S3 §9 | Out of scope: migration, which default stages each core kind ships, the implementation plan, per-surface visibility defaults, and priority. | D | a scope fence — true, but it bounds the document rather than describing the system | `core:plan` |
| 145 | S3 §5 | Three state fields plus the successor bookkeeping the `status` word obliges, and no others; the pipeline field names are the shipped ones rather than new spellings. | D | a field inventory — the rule it encodes is captured at #104 and #124 | — |
| 146 | S3 §4 | The slot table's four rows (`entry`, `active`, `suspended`, `terminal`) with an "examples of the role" column. | D | a vocabulary list; the operating fact (the slot carries the meaning) is #112 | — |
| 147 | S3 §2 | Question 3 (achievement) gets a field of its own so no reader has to infer it from the other two. | D | restates #104 and #107 | — |
| 148 | S3 §8 | The requirements table cites #11825, #12108, #11824, #7856, #2729, #2498, #2977 and `status_folds.py` line references. | D | a citation inventory; each individual requirement is either quoted as its own row or is background | — |
| 149 | S3 §3, §4, §6 | The mermaid state diagram, the pipeline flowchart and the reader-decision flowchart. | E | formatting | — |
| 150 | S3 front-matter | The front-matter block (`title`, `type`, `domain`, `doc_status`, `created`, `updated`, `ownedBy`, `subjects.team`, `aboutObjects`, `aboutSubjects`, `governingAgreement`). | E | metadata | — |

---

## Notes for the owner's review

**Why C sits where it does.** The 42 C rows form **ten families, and every one of the 42 is named below** —
the partition is total, so a ruling on a family leaves nothing unrouted. The largest families are the ones
the owner's ruling would settle most cheaply:

| family | rows | n | what the ruling would settle |
|---|---|---|---|
| **F1 — instrument and measurement caveats** (a reading's own limits) | 86, 94, 98, 135 | 4 | whether a source should yield *how to read a number* — a durable constraint — or only the number |
| **F2 — known defects** (live code contradicting the model) | 88, 95, 132, 136 | 4 | whether a recorded defect is a standing constraint or a change-history item that ages out |
| **F3 — restatements, near-duplicates and summaries** | 27, 28, 38, 141, 142 | 5 | the granularity-match question in vivo: one fact or two, merge or keep both |
| **F4 — governance and departure records** | 133, 134 | 2 | whether `OVERRIDES`/reversal records are system facts or our change process |
| **F5 — exact-key and scope-clause narrowing** | 92, 97, 139, 143 | 4 | one clause narrowing a rule to a single identifier, field or verb |
| **F6 — our own prose and disambiguation** | 30, 31, 34, 35, 100 | 5 | notes about how *we* write, with no consequence for the system |
| **F7 — an open or pending decision inside a recorded one** | 90, 91, 93, 140 | 4 | whether a carried-open question belongs in the durable set |
| **F8 — a code detail that also carries a rule** | 26, 87, 89, 96, 99, 131, 138 | 7 | whether implementation detail is dropped even when it is the only statement of a rule |
| **F9 — process/interface residue that may not survive the plan** | 29, 32, 36, 37 | 4 | things true of a plan's Phase 1 that a later reader would mis-take for design |
| **F10 — enumerations, rosters and inventories** | 33, 130, 137 | 3 | the aggregation boundary: is one roster one fact or seven rows? |
| **total** | | **42** | |

**A and E are both extremes here, and both are honest.** The A share (43.3 %) is high because these
sources are decision-dense; the E share (4.7 %) is very low for the same reason. A coding-session source
would invert it. That inversion is the defect #14936 names, and it is why the scatter test's loss
function has to be asymmetric — a run that drops A items and filters all the noise is a FAIL.

**No test run.** This artifact is prose and a table; no suite can fail on it, so none was invented.
`WORKTREE-REPORT.md` records **the markdownlint / docs-lint-baseline runs this PR's fix cycles executed**
(all exit 0, `check` → `VALID`, no total stated here because the report is the record) and nothing else —
there is no suite here for it to record.
⚠️ **The earlier form of this paragraph is superseded, not deleted from the record:** it said the report
carried *"0 suites"* and that `check` refused it with `no-suites`, which was true at that lane's exit and
stopped being true once the `docs` check's 27 lint findings were fixed and the runs were captured (see the
PR's fix commits). What stands is the point both forms make: **no test suite can fail on these files**, and
that is declared rather than papered over with a green-looking check. Per the brief: ⛔ no extractor prompt was edited
(`tortoise/extractor_v2.py` and the granularity contract are untouched), no scatter harness was built,
no context-size ladder was run, no profile system was implemented, no sources were batched, and
`compile_stories` was not touched.
