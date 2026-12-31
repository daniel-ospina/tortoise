---
title: "The unified write-time deduplication service"
type: engineering
domain: platform
doc_status: live
created: 2026-12-11
subjects.team: epistemic-team
aboutSubjects: Tortoise memory graph
aboutObjects: dedup_service.py, write path, D12/O4, Rung 0-3
---

# The unified write-time deduplication service (`#15700`)

> **Status:** implemented in `tortoise/dedup_service.py`. This document is the
> design record: what the service decides, in what order, what constrains it, and
> what it does **not** claim.

## 1. Why one service

Before `#15700` the write path held five deduplication implementations, and they
disagreed about defaults, about matching, and about what a fold may touch:

| site | what it matched | its problem |
|---|---|---|
| `sdk._resolve_dedup_hit` | `(pointKind, key)` / `(pointKind, content_hash)` | exact only, and its NOOP handler gated the fold on the surviving Point's `pt_` id, so a cross-document re-ingest of an SDK-minted claim **lost the new Source** |
| `dedup_classify` | in-capture exact + word overlap | a second composition of the same primitives, so it could disagree with the classifier about the same pair |
| `extractor_v2.classify_consolidation` | cross-capture lexical ladder | the conservative two-way content arm refused every genuine re-wording |
| `batch_normalise.identity_outcome` | the SOURCE axis of a fold | derived separately from the node axis |
| `near_dup_merge` | attachment-union fusion, gated on `flagged` | off by default |

One engine, one vocabulary, one guard. Every site above now calls
`dedup_service` (or `canonical_fold`, its single fold test), and
`tests/test_15700_unified_dedup.py` pins the behaviours;
`tools/measure_reingest_dedup.py` measures them. **`near_dup_merge` included**:
its safety guard is re-derived from the two claims by
`hard_never_across_difference` + `canonical_fold` (see §4.1), so the
`flagged`/`difference`/`identity` operands its caller passes are an optimisation
and never the guarantee — a direct caller passing an empty identity set cannot
fuse a distinguishing pair.

## 2. The five outcomes

| outcome | mints a Point? | what happens |
|---|---|---|
| `NOOP` | no | the claim exists **and already carries this source** |
| `ATTACH_SOURCE` | no | the claim exists; the new `Source` is linked to it |
| `MERGE_ATTACHMENTS` | no | the claim exists and its attachment set must be **unioned** onto the survivor |
| `SUPERSEDE` | yes | a value revision: a new claim for a changed value |
| `NEW` | yes | nothing matched |

`DedupDecision.decision` maps these onto the legacy four-word classifier
vocabulary in exactly one place (`_LEGACY_WORD`), so a caller that still branches
on `NOOP`/`MERGE`/`UPDATE`/`ADD` keeps working and the two vocabularies cannot
drift.

## 3. The four rungs

The order is a **cost ladder**: each rung is more expensive than the one above.

**Rung 0 — document fingerprint (extraction mode).** `compute_extraction_fingerprint`
hashes the document bytes **together with** the extractor version and the active
packs' hash. Identical bytes shipped under a new extractor or a new pack set do
**not** match, because those change the claims the bytes produce — a
bytes-only fingerprint is a stale cache, and a stale cache silently drops
knowledge. A hit means the extraction already happened: the new `Source` is
attached to the surviving (non-terminal) claims and no model call is made.

The two version inputs are computed, never defaulted (#15700 review P2):

- **extractor version** — `sdk._v2_extractor_version_token()`, a cached digest
  over the extractor's own prompt/contract constants (`S1_TMPL`, `S2_TMPL`,
  `S4_TMPL`, the output contracts, the untrusted-data clause and
  `_prompt_contract()`) plus the selected `TORTOISE_EXTRACT_MODEL`. A prompt or
  contract edit therefore changes the token at the next process start — which is
  the deploy boundary — instead of leaving it pinned at the literal `"v2"`.
- **packs hash** — `_v2_fingerprint_packs_hash(master)` over the master the
  extraction ran against; the capture lane builds it with
  `build_master_list(sdk)` when no master was threaded, so a pack install or
  uninstall invalidates the fingerprint instead of degenerating to `""`.

⛔ **The stamp is an EPHEMERAL graph-cache hint, not journalled state.**
`record_document_fingerprint` writes `SET s.lastExtractedFingerprint` through the
vendor write verb and emits no `:GraphEvent`, so `derived == replay(journal)`
does **not** hold for it: a rebuilt graph loses every stamp and Rung 0 simply
re-extracts once. The bounded cost is the reason that is acceptable; the
`extractedFrom` source link is the durable half and it IS journalled (#7704).

*Availability:* `sdk._extract_session_v2(..., document_fingerprint=False)`.
**Off by default**, deliberately: the fast path replaces the extractor's own
per-capture receipt (the money abstention, the §4.7 value-without-instant
notice), and the re-capture receipt-parity contract is pinned by
`test_capture_session.py`. A caller that wants "+0 claims, +0 model calls" asks
for it; `force_reextract=True` overrides even that.

**Rung 1 — exact identity (zero model cost).** `(pointKind, key)`,
`(pointKind, content_hash)`, the user-forced `aliases[]` fold (`#15794`), and the
parent-scoped entity identity. The entity leg **delegates** to
`entity_identity.resolve_fold_name` and never mints (a fold-time mint cannot be
journaled, so replay would produce a different id).

⛔ An exact content match is **not automatically a fold**: if the candidate names
an entity the prior does not, folding would drop that evidence, so the decision
falls through to the ladder where `merge_flagged` can authorise the lossless
union.

**Rung 2 — hybrid candidate retrieval, on a dedicated claim budget.**
`retrieve_claim_candidates` ranks the graph-neighbourhood rows (`#15456`) by
lexical overlap, by an exact alias match (a user-forced merge ranks above any
similarity), and by cosine similarity **when the caller has embeddings**.
`budget` is a budget for **claim** candidates specifically, so entity work can
never spend it. In the extractor, `_leg_order` serves the claim leg first and
`_LEG_RESERVED` caps each leg, because either half alone reintroduces starvation
from the other side.

**Rung 3 — the guard, then the decision.** In this order, and the order is the
safety property:

1. **`hard_never_across_difference`** — the unbypassable guard. It keeps every
   dimension D12/O4 names (numbers, names, negations, conditions, dates, scopes,
   role inversions, language, possessive/connective/polarity substitutions) and
   narrows only three paraphrase-neutral arms: the generic two-way content arm
   (which made re-wordings indistinguishable from substitutions), one-sided
   authorial/demonstrative pronouns (`_FOLD_NEUTRAL_PRONOUNS`: first-person
   `i`/`we`/possessives and bare `this`/`that`/`these`/`those`), and the
   present-frame word `_FOLD_DATE_FRAME = {"today"}` (absolute dates are never
   dropped).
2. **`value_anchored_paraphrase`** — the deterministic high-confidence arm: same
   value **sequence**, same absolute dates, a shared content anchor. This is the
   "deterministic semantic-threshold auto-fold" the issue names as the
   offline/keyless alternative to a model call.
3. **the adjudicator** — an OPTIONAL injected closed-choice callable, bounded by
   `DedupPolicy.adjudicator_timeout_s`. It may answer only a boolean
   `same_claim` (with a `prior_id`) or `updates_prior`; a free-form verdict is
   **discarded**, because a verdict that can return prose is a verdict that can
   rewrite a canonical claim. A timeout, an exception or an absent adjudicator
   degrades to `NEW` + `possible_duplicate` — the fail-safe direction.
   ⛔ **Its `prior_id` is validated against the guard-clean candidate set** and
   nothing wider: an id the guard refused, or one that names no candidate at
   all, is a refusal (`NEW` + `possible_duplicate`), never a fold. The
   adjudicator is an injected model call, i.e. exactly the component D12/O4
   assumes may be degraded or prompt-injected, so the reply may not choose a
   prior the deterministic guard did not clear.

### Which caller supplies which rung's inputs

⛔ Stated explicitly so the doc does not over-claim wiring (#15700 review P3).
`resolve_claim` is an internal seam with keyword-only capability inputs; a rung
runs only when the caller supplies what it reads.

| rung | input | supplied today by |
|---|---|---|
| 1 | `key`, `prior_keys` | `_resolve_dedup_hit` resolves explicit `key` directly before calling `resolve_claim`; `prior_keys` inside `resolve_claim` — **no caller yet** |
| 1 | `prior_aliases` (user-forced fold) | `_resolve_authored_paraphrase` reads `n.aliases` in `_claim_candidate_rows` and passes `aliases`/`prior_aliases` to BOTH `retrieve_claim_candidates` (Rung 2) and `resolve_claim` (Rung 1 `_alias_identity_hit`) |
| 2 | candidate rows + `embeddings` | `_claim_candidate_rows` (authored door); embeddings only when the caller holds them |
| 3 | `merge_flagged` | the extractor's `S2.2b VET` fusion path |
| 3 | `source`, `prior_sources` | `_create_point`'s fold branch and `_extract_session_v2`'s NOOP loop — the two write seams that own the source axis |
| 3 | `adjudicator` | **no production caller today** — an exported, optionally-injected seam; its safety contract is pinned by test |

A rung with no caller is inert by construction (nothing supplies its input), and
that is the honest state: the parameter exists so a caller can arm the rung
without a second implementation, not because it is already armed.

## 4. What constrains it

**D12/O4 — union the attachments, never fuse the claim.** `Point.content` is
canonical and no outcome here rewrites it. A fold attaches the incoming `Source`;
when the candidate names an entity the prior does not, the outcome is
`MERGE_ATTACHMENTS` carrying the union, never a `NOOP` that silently drops the
candidate's evidence.

⛔ **The union and the source link are TWO axes, and `MERGE_ATTACHMENTS` carries
both.** They are independent: a claim can arrive from a source the prior does
not carry *and* name a new entity. `_source_outcome` therefore measures the
source axis FIRST and reports it as `source_state` (`absent`/`present`/`unknown`)
alongside `MERGE_ATTACHMENTS`, so the write seam attaches the source as well as
unions the entities. Returning the union "instead of" the source answer is how
the provenance loss #7704 fixed for the exact-match fold came back through the
union door, and `batch_normalise.identity_outcome` measures the same axis on its
`merge` rung for the same reason.

**Write and reconciliation paths.** Both the write door and the scheduled
reconciliation worker pass candidates to the service. Belief recomputation
in `dream.py` remains separate.

**No public surface growth.** The service is internal: it unifies behaviour
*behind* the existing write doors, so `TOOL_REGISTRY`, the SDK's public method
set and `docs/ONTOLOGY.md` are untouched.

**Authored writes.** `dedup=True` is the default for `create_entity(type="point")`
and `create_point`. A fold returns `folded_into`, `dedup_outcome`, `dedup_match`
and a `dedup_folded` advisory naming the `dedup=False` bypass. A value revision
is deliberately stored as a **new** claim with `possible_update` instead of
superseding: an 800 ms adjudicator guess must never retire a live authored
belief.

## 4.1 The fusion (`near_dup_merge`) asks the same guard

The `MERGE` verdict from `S2.2b VET` authorises a lossless FUSION: the prior's
text survives byte-identical and the union of both sides' attachments is written
onto it. Because a fusion WRITES, its guard is re-derived inside
`near_dup_merge._service_never_across` from the two claims themselves —
`hard_never_across_difference` refuses any D12/O4-named dimension (numbers,
dates, negations, conditions, scopes, languages, role inversions), and
`canonical_fold` decides the `substituted_content` class, which is where the pure
token REORDER the lexical band has always folded on the capture lane lives
(`#5329`). The caller's pre-computed `identity`/`difference` operands are still
honoured, but they are an OPTIMISATION: the re-derivation is what makes
`flagged=True` + an empty identity set insufficient to fuse two rival claims.

## 4.2 Record retrieval and retrospective reconciliation (#17490)

The scheduled worker takes the default graph namespace and record tenant from
one control-plane row. The SDK carries that tenant into both searches. The
authored window keeps the reciprocal-rank fusion score when it hydrates an ID,
including IDs already in the recent graph rows. Up to a third of the shortlist
(at least one slot when available) gives priority to record hits after
structural, exact and alias matches. The normal claim resolver decides whether
a shortlisted claim can fold.

| Retrieval state | Meaning | Reconciliation cursor |
|---|---|---|
| `unconfigured` | No record DSN. Embedded blocking supplies candidates. | Eligible to advance |
| `ok` | Every attempted leg answered, including an empty answer. | Eligible to advance |
| `degraded` | Some searches answered and others failed. | Hold for retry |
| `failed` | Invalid configuration, missing tenant or no successful search. | Hold for retry |

A cold optional embedder stays cold. Failed legs are listed separately as
`configuration`, `fts` or `vector`. An authored write can still use the graph
window. The worker retains incomplete work even when another leg found hits.

The retrospective pass indexes live claims by resolved anchor, informative
terms and an ordered predicate with numeric slots. Dense anchor, predicate
and unanchored token postings are paged after source eligibility checks.
The point limit bounds dirty inputs while the index still includes older
claims. Selection and checkpointing use the same order, by the latest change
to a Point or its non-agent Sources and then Point ID. A shared Source edit
can span several cycles without repeating the first Point. Eligibility,
existing NAND and Clarify pairs, and completed negative assessments are
checked before the pair budget. A separate
`ConsolidationWatermark` entry stores examined pairs and a cursor for each
dirty Point. Each cursor fingerprints its own Point version and the ordered
IDs of source-independent peers in each posting it actually uses, within
the same anchor set and claim kind. The same ordered list determines the
density threshold, the cursor fingerprint and each page slice. An anchor
covers a token posting only when its eligible count exceeds the token cap.
Adding or removing a same-source peer cannot change paging mode. A peer
edit that preserves eligible membership and order leaves the cursor intact.
Assessments track both endpoint versions separately.

Each dirty Point ranks eligible pairs by fewest attempts in the current
scan, then by descending retrieval score and finally by stable pair ID.
Edits invalidate a negative assessment but retain the pair's attempt count,
so a repeatedly edited pair ranks behind untried pairs in the same queue.
Counts drop when either Point leaves the live index or the scan finishes.
The worker starts with distinct first choices and takes one unique pair
per turn in round-robin order. A pair shared by two queues costs one slot.
Each queue retains responsibility for its own unranked tail. If a shorter
queue can advance because its remaining comparisons also occur in another
queue, the worker checkpoints those pairs in `deferred`. They survive a
restart or completion of either Point's cursor. On the next pass the worker
checks that both endpoints are live, still match in kind and anchors, have
independent Sources and remain unresolved. The deferred queue takes its own
round-robin turn, ordered by fewest attempts and then stable pair ID.
An unselected deferred pair keeps the watermark open. Every intermediate
checkpoint also retains each selected deferred pair until its own graph
write succeeds or the checkpoint records its negative assessment. A fold
journal takes responsibility for that exact pair only. If the worker stops
between journaling a fold and attaching its evidence, recovery can still
resume the other selected comparisons. Failed retrieval legs, stale
endpoints and capped writes hold the affected cursors while other Points
can advance.

For disjoint pages of `W` comparisons, `K` busy queues and a pair budget
`B >= K`, each queue gets at least `floor(B / K)` turns per pass. With stable
membership, no shared backlog, write or retrieval failures and one such page per
queue, the first comparison on page two runs by pass
`ceil(W / floor(B / K)) + 1`. For two busy queues and a 32-pair window,
candidate 33 is reached on pass three at budget 32 and pass two at budget 64.

Dense postings resume by page. Record retrieval excludes previously seen
IDs because expanding either search can promote an unseen result to the top
of the fused ranking. Each leg counts repeated IDs once. Its initial
`cap` is twice the page size plus the number of excluded IDs. A full prefix
with fewer than `cap` distinct IDs triggers progressively larger reads at
`2 * cap`, `4 * cap` and `8 * cap`, even if an intermediate read adds no IDs.
The leg stops early on a short response or enough distinct IDs. At the
bound, a duplicate-heavy prefix signals another page only if it contains
an unconsumed ID. A longer duplicate run can hide hits beyond that bound.
Negative assessments survive page changes and apply across graph and record
retrieval until either endpoint version changes or the scan completes.
Only a completed pass advances the dirty watermark. The watermark records
draft Point IDs so a promotion to live re-enters incremental reconciliation
even when its timestamp stays unchanged. Incremental passes retain unprocessed
promotions without rewinding the cursor and remove folded IDs only after a
successful write. A forced scan resets the cursor to its last processed Point
or clears it if the scan is empty, so the next incremental pass can resume.
A dry run writes neither progress nor graph changes.

AD-2 separates candidate generation, deterministic classification and
confirmation. Every path, including arithmetic constraints and duplicate
folds, first requires two declarative claims. The worker normalizes curly
quotes and checks the entire claim for modality and uncertainty before
removing any framing. A prefix such as `Reportedly -` or `If funding arrives:`
cannot turn a qualified statement into an assertion. Before checking modality,
conditions, framing and trailing tags, the worker replaces CLI long options
(including `` `--draft` ``, `--provided` and `--given`) with a neutral token so
that `--verbose:` leaves a subsequent `Rejected:` label visible. The worker checks
both the assignment value and subsequent labels, whether spaced or adjacent,
as in `--mode=fast+safe: Rejected:`, `--mode=fast:Rejected:`,
`--mode="fast_mode":` and `--mode="":`.
`-draft`, `--draft-`, `--draft--idea` and explicit draft labels still trigger
abstention. The worker skips list markers and checks consecutive leading labels. It uses
adjacent whitespace to distinguish a bullet in `* **Draft**:` from nested
emphasis in `*Note: **Draft***`. Quotes, brackets and parentheses can also
nest. A benign first label does not end the scan. For example,
`**“Draft”**:`, `**Note** **Draft**:` and `**Note** [Draft]:` all cause
abstention. The scanner checks labels without a character or word limit.
Colons, en and em dashes, spaced hyphens (` - `) and double hyphens
(` -- ` or `word--word`) can end labels.
It recognizes `Draft for review -` and `Project status, **Idea**:` while
preserving hyphenated names. Only short, benign headers are discarded at
a dash. Slash and pipe separators, numbered labels and adjacent brackets
are supported, including `Note / **Idea**:`, `Note | **Idea**:`, `Idea #2:`
and `Idea(v2):`. Each label segment is checked for conditional openers,
including after commas and semicolons in `Note, Given funding:` and
`Note; Given funding:`. Expressions of uncertainty such as
`probably` and `unconfirmed` disqualify the claim even in its body. Discarded
frames and trailing tags also reject negation, contractions such as
`won't` and disavowals such as `Rejected:`. The scanner works backwards
through consecutive parenthetical, bracketed, quoted, emphasized and
dash-separated tags, ignoring intervening punctuation. After a closing
wrapper it checks consecutive comma- or semicolon-separated comments
of one to four tokens each. A longer comment stops that wrapper scan.
The dash parser checks the entire trailing clause, including longer
comments. This exposes `(Idea), verified, confirmed.`, `-- idea, verified.`
and `— idea, verified by the finance team.` without treating a correction such as
`60%, not 50%` as a tag. Without a separator, a benign emphasized
subject stays in the claim, as in `**Kestrel** provided 10 seats.`
The worker also abstains on recognized questions, hypothetical language,
modals including `must` and
`shall`, and embedded conditions such as `in case` and `provided that`.
Deterministic question recognition rejects question marks (`?` or `？`),
clauses opening with a recognized question, auxiliary or conditional opener
(such as `Did it pass.` or `Does this work.`) at the start of the claim,
after a hard blank-line paragraph break, or after sentence-terminating
punctuation (`.`, `!`, `;`, `！`, `。`, `；`, or `．`; single soft line
breaks and Unicode ellipses (`…`) do not force a clause break so wrapped or
paused statements such as `Kestrel\nis active.` and `Kestrel… is active.`
keep folding, while ASCII ellipses (`...`) are context-dependent: an attached
ellipsis on a plain word such as `Kestrel...` ends the token with `.` and
breaks the clause, whereas a standalone multi-dot token such as ` ... ` or
`...` after an emphasized capitalized subject (`**Kestrel**...`) breaks the
clause only when already at a boundary or without a capitalized subject, as
in `The service ... is active.` versus `Kestrel ... is active.`), and
ambiguous period-separated
continuations after an abbreviated subject followed by an inverted-copula
possessive construction (`Kestrel Inc. is this team's vendor. Acme runs.`
abstains conservatively unless terminated by `!`). Without a part-of-speech
tagger or model call, unpunctuated statements opening with an arbitrary
non-opener capitalized word before a lowercase auxiliary (such as
`Really did it pass.` versus `IBM did it well.`) remain outside deterministic
question classification and rely on explicit question punctuation or opener
position. Likewise, when an emphasized phrase inside a discarded label opens
with a lowercase subject verb (`is`/`are`/`was`/`were`/`am`/`has`/`have`/`had`/`do`/`does`/`did`)
followed by a determiner or possessive subject and a lowercase predicate or
verb token inside the emphasis (including trailing objects, numbers, tags, or
sentence periods), deterministic AD-2 classification abstains conservatively
rather than guessing part-of-speech between inverted questions
(`[Kestrel Inc. **is the service ready**.]`,
`[Kestrel Inc. **has the service failed**.]`,
`[Kestrel Inc. **is the service safe**]`) and multi-word predicate nominals
(`[Kestrel Inc. **is the primary vendor**.]`,
`[Kestrel Inc. **is the primary vendor**]`); unemphasized labels
(`[Kestrel Inc. is the primary vendor.]`), verb-only emphasis
(`[Kestrel Inc. **is** the primary vendor.]`), single-noun, proper-noun,
non-determiner or single-possessive predicates
(`[Kestrel Inc. **is the vendor**.]`,
`[Kestrel Inc. **is the Acme Corp**.]`,
`[Kestrel Inc. **is very active now**.]`,
`[Kestrel Inc. **is Acme's vendor**.]`,
`[Kestrel Inc. **is the team's vendor**.]`), and phrases whose predicate falls
outside the emphasis (`[Kestrel Inc. **does the service** work]`) continue to
fold.
Bare `provided` and `providing` require a simple alphabetic subject and
direct object, as in `Kestrel provided 10 seats.` The subject must be a
capitalized name or a single noun after an article. Selected auxiliary
verbs are allowed. Names containing digits or punctuation and second
clauses cause conservative abstention.
A difference that vetoes an O4 fold does not establish a
contradiction. Confirmation requires matching context and an independent
witness for the changed value or polarity. Scalar confirmation requires a
single exact measurement of the same population.

Both scalar claims must start with the complete name of a shared resolved
anchor. Without an anchor, each must start with a single capitalized name.
Only technical qualifiers (`api`, `queue`, `depth`, `rate`, `retention` or
`telemetry`) may follow that name before the attribute or retention verb.
After checking both raw claims for labels, the worker ignores matched
leading Markdown emphasis or inline code around the subject when comparing
measurements. For example, `**Kestrel** timeout is 10 seconds.` can conflict
with `Kestrel timeout is 20 seconds.` Each subject retains its original
capitalization for validation. Scalar confirmation abstains on strikethrough,
scare quotes and differing scope prefixes such as `Region A:` and `Region B:`.

The retained object may be a single alphabetic head, optionally preceded
by `all` or `every`. A timeout, latency or duration with a `for` scope
requires the name of a shared resolved entity distinct from the subject.
The worker removes an optional `all` or `every` before matching that name.
Both Points must reference Pipelines for `for all pipelines` to qualify,
just as both must reference Checkout for `for Checkout`. Unanchored
scopes including `for every customer` and `for every sunrise`,
definite descriptions such as `the customer`, pronouns, adverbs and
recognized temporal heads such as `noon`, `Mondays` and `holidays` cause
abstention. The deterministic pass makes no model calls.
Bounds, samples, partitions and available configurations also cause
abstention. Retention, timeout, latency and duration require a recognized
time unit. Limits require an explicit unit and, for rates, a valid denominator
such as `minute` in `requests per minute`. Units distinguish measurements
from calendar references. For example, `2000 milliseconds` is a measurement
even though the same number could also name a year.

Arithmetic conflicts use the named rule and the pass's cached declarations
to verify the subject, period, units, terms and bound. High-impact
conflicts compete by descending VOI, then stable claim IDs, for at most five
D7 slots. Clarify stores graph Source IDs. Low-impact conflicts use NAND under
`#14924`. The worker rechecks both endpoints before writing.

An automatic fold requires a shared dedup decision and a proposal slot.
Only a live Point can survive a fold. It takes precedence over a draft
regardless of source count or confidence. A draft can fold into a live
Point, but two drafts await promotion. A status change invalidates the
previous assessment and the interrupted transfer's snapshot.
Before attachment, the worker journals the original witnesses, the URL
for each Source ID (`urls`) and the edge read version for each URL
(`reads`). The journal and graph retain those
versions even when a Source has since changed. An unversioned read stays
unversioned. Before attachment and again before marking the duplicate,
the worker reads both Points' authoritative `extractedFrom` edges. Incoming
Source IDs, URLs and edge versions must match the pinned snapshot. The
survivor must start within the intended union and finish with exactly that
union and its read versions, backed by `extractedFromAll` and
`sourceVersionTransit`. An edge without a Source ID or URL invalidates
the read. If incoming evidence changes during attachment, the worker
leaves the incoming Point live, clears the stale transfer and defers the
pair. The next pass can include newly added Sources in a fresh union.
Incompatible reads of the same Source keep both Points live.

Immediately before marking the duplicate, the worker checks live claim
eligibility and reads the evidence on both Points. The incoming edges
must agree with their replayable properties throughout the transfer.
A single conditional graph write requires a live survivor and compares
both Points' content, kind, status, context and review fields with the
assessed snapshots. A missed comparison
writes no marker, revision event or dirty root. The worker reads back the
marker, endpoints, anchors and evidence after the write and again after
clearing the fold checkpoint. If the latter check fails it restores the
checkpoint before attempting compensation.

The journal stores the incoming Point's original review decision, target
and nullable review flag. Compensation restores those exact values only
while the Point still carries this merge to this survivor. A different
decision or target belongs to the concurrent writer. If the original
marker remains after attempted compensation, the journal stays open.

The in-memory `fold()`, single-event `apply()` and batch `rebuild_all()`
replay `DedupeRecorded` and `DedupeRejected` snapshots in sequence with
`PointRevised`. They update only the review decision, target and flag
present in the snapshot of an existing Point. A temporal review can set
the flag alone. An omitted field retains its value, explicit null clears
it and `false` remains stored. A later creation in the same journal
supersedes only the fields it writes. Batch replay applies the same
precedence to review fields on `PointPromoted` and `OperatorPromoted`
snapshots. Deleting and recreating a Point resets all three fields,
including when a promotion preceded deletion.

On restart, a non-dry pass checks an outstanding marker even without dirty
Points. It requires a live, unrejected survivor, a nonterminal incoming
Point, two declarative claims and a match against the saved content,
kind, status, context and anchor digest. A failed check, an incomplete evidence
read or an incoming edge or read version missing from the survivor
triggers an attempt to reopen the owned marker for reconsideration.
The marker write is atomic. Evidence transfer,
checkpointing and verification are separate operations, so these checks
cannot cover a crash after journal clearance or edits after verification.

Only the interrupted pair can use those saved witnesses on retry. The
worker rechecks both Points, their lifecycle status, claim kinds, contexts, anchors,
declarative content and review status. A digest binds both endpoints to
their original content, kind, status, context and anchors. The original witnesses
must still be independent, the incoming Sources unchanged and the survivor's
Sources between its original set and the intended union. Before reserving
a retry slot, the worker checks each saved ID-to-URL binding against the
scan and both Points' live edges and read versions. Even a swap of two
URLs invalidates a retry. The worker checks the bindings again at execution.
It discards a stale journal entry before
allocating the comparison budget. Unrelated comparisons
keep their turns and any remaining progress stays checkpointed.
The original claim and its wording remain available. Automatic folds do not
create user-approved aliases. This worker runs outside `dream.py`.

## 5. The residuals, stated rather than hidden

1. **A non-contiguous multi-position substitution** between two value-equal
   statements still folds. "The deploy succeeded under load at 3pm" and "the
   deploy failed under stress at 3pm" change TWO separate content positions and
   nothing is inserted or dropped, so the alignment is two independent
   one-token swaps rather than one swapped block — and the fold guard's
   substitution arms read a contiguous block (`_pure_single_slot_substitution`
   for arity 1, `_pure_block_substitution` for arity ≥ 2). The same holds for an
   UNEQUAL-length substitution with nothing added or dropped ("migration claim" →
   "sighting report log"). Both are bounded by the value-agreement precondition
   (the first dimension D12/O4 names) and by the shared anchor; a CONTIGUOUS
   substitution of any arity is refused, a re-ordering is refused
   (`_reordered_content`), and a re-bound value pair is refused (the
   anchor-permutation check). Measured against the whole committed `#5080`
   corpus: **0 of 77** rows are folded by the arm.
2. **The authored candidate window** is seeded on a Postgres-backed deployment
   from the record's full-text (`record_lexical`) and dense (`record_vector`)
   legs, RRF-fused and bounded (`#17490`), so an older cross-source paraphrase
   outside the recency window is still found. On a record-less embedded graph
   the portable fallback remains the most recently updated live claims of the
   same `pointKind`, capped by the policy budget's fan-out; a paraphrase whose
   prior falls outside *that* window is minted, not folded — the fail-safe
   direction — and the miss is visible as a duplicate rather than as silence.
3. **The atomic point write (#9879) is in-process on embedded engines and
   cross-process on the Postgres record lane.** `dedup_service.claim_write_locks`
   serialises every identity of a claim (content hash, key, explicit id) in
   one process, and `sdk._create_point` additionally takes session-level
   Postgres advisory locks for those identities on a record-armed deployment
   while resolving the authoritative dedup hit from `public.point` before
   minting; the PointAdded record commits before the cache fold and the
   session advisory locks hold across it (released after the fold). An
   embedded (`db_path`) engine is single-process by construction. A record
   outage degrades the cross-process guard to the local lock with a WARNING
   (the record write itself is fail-soft and counted there). Journal kinds and
   `dedup=False` writes take no lock — they mint by definition and have no
   check-then-create window.
4. **Rung 0 is opt-in** (see §3), so the "+0 model calls" indicator is delivered
   to callers that ask for it rather than to every existing capture.

## 6. How the change was graded

`tools/measure_reingest_dedup.py` is the instrument (`#15770`). Before and after
this change, on the same tree family:

| metric | before | after |
|---|---|---|
| `paraphrase_duplicate_points` | 2 | **0** |
| `paraphrase_source_attachments` | 0 | **2** |
| `exact_minted_id_skipped_folds` (witness lost) | 3 | **0** |
| `exact_minted_id_source_link_delta` | 0 | **3** |
| `paraphrase_narrow_folded` | False | **True** |
| `authored_paraphrase_folded` | False | **True** |
| `never_across_unsafe_folds` / hostile / collapsed / rivals closed | 0 | **0** |

`precision_clean=True recall_clean=True`, `improvements=6 regressions=none`.

⛔ The instrument grades the **strict** ladder on axis 3 while the new arm's
precision is pinned by `tests/test_15700_unified_dedup.py`; both readings are
published in the receipt's `coverage`, and neither is a substitute for the other.
