"""Per-org quota enforcement shared by REST and MCP (#329, #683, #686).

Design: limits are resolved ONCE by the authenticated caller
(``hosted_api.get_current_org`` / MCP ``OrgResolutionMiddleware``) via
``resolve_org_limits`` and passed to ``enforce_org_limit`` — never re-fetched
per write.

Fail-closed decision (#686)
~~~~~~~~~~~~~~~~~~~~~~~~~~~
Counting is **fail-closed**: any counting exception raises
``QuotaCheckError`` (server error), never a silent pass.

Rationale:
- **Money at stake.** Fail-open would let free-tier orgs exceed paid limits
  undetected during a DB outage — direct revenue risk and abuse vector.
- **Fail-closed is the secure default.** When you can't verify, don't grant.
- **Customer harm from fail-closed is bounded.** A DB outage that breaks
  count queries typically also breaks the actual write (same store) — we're
  failing fast, not adding net-new unavailability.
- **Alerting mitigates ops risk.** Every count failure is logged at ERROR
  level with org_id and resource, so operators see the outage immediately
  and can decide whether to temporarily disable enforcement.

Import topology: stdlib-only at module level; ``tortoise.sdk`` imported
function-level inside the helpers to avoid any cycle (hosted_api → mcp_server
→ mcp_auth → sdk is the canonical direction; quota is a leaf consumer).

No org context (stdio/operator) → ``enforce_org_limit(None, ...)`` returns
cleanly (skip) — mirrors REST ``_check_org_limit``'s ``if not org_id: return``.
Batch caps are unconditional in both modes.

Downgrade-over-limit decision (#683)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
When an org downgrades (e.g. Builder→Free) while over the NEW tier's limits
(e.g. 2 memberships but Free allows only 1), the downgrade MUST be BLOCKED
with a clear error message listing which limits the org exceeds.

Rationale and decisions:
- **Block downgrade (not graceful-degrade).** Allowing a downgrade that
  immediately locks out members or breaks graphs creates a trust-destroying
  experience: the dashboard shows Free features, but the org has 2 members
  and 2 graphs — inconsistent and confusing.
- **No silent pass.** Trust requires that published limits are real limits.
  If an org can be over-limit on a lower tier, the limits aren't real.
- **No auto-delete.** Never delete data to fit a downgrade. The org must
  explicitly remove members/graphs before the downgrade can proceed.
- **Stripe webhook downgrade path (future, #310).** When the
  ``customer.subscription.updated`` webhook processes a tier downgrade, the
  ``mirror_subscription`` handler should check limits via this module BEFORE
  applying the new tier: if the org exceeds the new tier's limits, the
  downgrade must be rejected (log + alert), keeping the org at its current
  tier until the over-limit condition is resolved by the org owner.

  Until #310 lands the Stripe integration, there is no user-facing tier-change
  REST endpoint — the decision is a documented policy, not a live code path.
  The ``org_update`` SDK method (registry-level, no REST surface) used to allow
  tier/limit writes for operational relief, without checking downgrade
  preconditions (operator intent overrides). #4282 **deleted that method**, so
  there is now no SDK affordance for the relief this paragraph describes — a
  reader must not treat this policy as an available lever.
"""
from __future__ import annotations

import logging
import os
import tempfile
import threading
from datetime import UTC, datetime

_logger = logging.getLogger(__name__)


def _make_sdk(*, namespace: str | None = None):
    """Build a TortoiseSDK with hosted_api._make_sdk's precedence (inline copy —
    quota is a leaf consumer and must not import hosted_api).

    URI mode (docker:// / redis:// / rediss://) when TORTOISE_DB_URI is set;
    else embedded via TORTOISE_DB_PATH (default /data/tortoise.db) with a
    tempfile fallback when the volume is unwritable (test env).
    """
    from tortoise.sdk import TortoiseSDK  # function-level: avoid cycles
    if os.environ.get("TORTOISE_DB_URI"):
        return TortoiseSDK(namespace=namespace)
    db_path = os.environ.get("TORTOISE_DB_PATH", "/data/tortoise.db")
    try:
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
    except OSError:
        db_path = os.path.join(tempfile.gettempdir(), "tortoise.db")
    return TortoiseSDK(db_path=db_path, namespace=namespace)


# ── Batch-cap constants (unconditional — both modes) ───────────────────────
MAX_CHECKPOINT_ITEMS = 500
MAX_FILE_DECISION_OPTIONS = 50
MAX_FILE_DECISION_EVIDENCE = 100
MAX_TAGS_PER_POINT = 50
MAX_OPERATOR_TARGETS = 500
MAX_SESSION_TURNS = 500
#: #15761 Slice 1: synchronous raw text/markdown ceiling (~25k tokens) for
#: `tortoise_ingest_knowledge(text=...)`. Keeps hosted HTTP MCP extraction
#: safely inside client timeouts; larger documents and binary formats route to
#: async jobs in Slice 2 (#14718).
MAX_INGEST_TEXT_BYTES = 100_000
MAX_EXTRACTIONS_PER_TURN = 200
MAX_ANALYZE_LLM_PER_MIN = 60
#: #1987 Task 6: per-org per-minute LLM-call budget for the ask lane
#: (mirrors ``MAX_ANALYZE_LLM_PER_MIN`` — the #329 pattern). Per-process
#: (in-memory) scoping: a multi-worker uvicorn deployment scales the
#: 60/min bound ×workers.
MAX_ASK_LLM_PER_MIN = 60
MAX_DREAM_FULL_PER_HOUR = 6

# ── Value-first mining budget + Layer-1 payload caps (epic #909 §4.4) ────
# Per-session CUMULATIVE budget: net-new non-episodic delta, post-
# reconciliation (consumed by the commit endpoint, epic #909 slice 5).
# soft → WARN telemetry at 15; hard 25 → hold (PL3); ceiling 50 → 402.
MAX_VALUE_POINTS_PER_SESSION = {"soft": 15, "hard": 25, "ceiling": 50}
# Layer-1 RAW payload point count cap → 422. Deliberately NAMED differently
# from the budget ceiling (also 50) to prevent wiring the wrong 50 (plan
# R-decoupling, §4.4): the raw cap is independent of the budget check.
MAX_PAYLOAD_POINTS = 50
# Layer-1 per-type payload caps → 422 (independent, not summed).
MAX_ENTITIES = 500
MAX_OPERATORS = 500
# #4051: the three COLLECTION caps the per-type set was missing. These
# arrays are what make a single request's stored-growth unbounded; the write
# path (``_execute_commit_writes``) consumes them ONE ENTRY at a time:
#   ``events[]``           → one ``:Event`` node + its ``produces`` edge (+ one
#                            ``MERGE`` per ``about_entities`` name) PER ENTRY
#   ``sources[]``          → one ``:Source`` PER ENTRY
#   ``provenance_refs[]``  → ONE session ``:Source`` regardless of count, but
#                            its stored ``provenance_spans`` property is EVERY
#                            ref's ``spans`` concatenated and its basenames
#                            fill the ``session_ref_urls`` extraction map, so
#                            the array still grows stored data per entry
# With no count cap the only bound was the 8 MiB request body: at the 1000-
# char event-content cap that is ~8k event nodes from ONE legal request, at
# 300 requests/min/key. Same number as MAX_ENTITIES/MAX_OPERATORS — and the
# same KIND of bound: a request-SHAPE bound (Layer-1 → 422), never a
# retention bound. It does not cap what a tenant may keep, so the unlimited-
# retention rulings (#4010 sessions, #3853 no eviction window) stand.
#
# RESIDUAL (known, deliberate): ``MAX_PROVENANCE_REFS`` bounds the NUMBER of
# refs, not the SIZE each carries — ``ProvenanceRef.spans`` has no item cap
# (``commit_schema.py`` ``class ProvenanceRef``), so ``provenance_spans`` is
# still bounded only by the 8 MiB body. Capping ``spans`` would reject a
# legitimately long document's span list, so the count cap is the honest bound
# here: it grows ONE node's property, not the node-minting multiplier the
# events/sources caps close.
# TWO further per-entry growths are deliberately NOT bounded here, because
# neither adds a graph node and both are pre-existing on surfaces of their own:
# Point and Event slots can grow the journal by one EntityBindingRefused
# or EntityLinked record per entry. ProvenanceRef.spans grows the property
# above. These caps bound node counts, not the entire commit payload.
MAX_EVENTS = 500
MAX_SOURCES = 500
MAX_PROVENANCE_REFS = 500

# ── #4051 §3.1: the per-ORG ingest budget on the commit lane ───────────────
# WHAT THIS IS. A per-ORG, rolling-60s allowance on the STORED BYTES a tenant's
# ``POST /v1/sessions/commit`` requests may add, refused with 429 +
# ``Retry-After``. It is a THROTTLE (bounds the rate), NOT a cap (bounds the
# total) — see the RESIDUAL block below for what it deliberately leaves open.
#
# WHY IT EXISTS. The commit lane's only org-limit gate used to be the flat
# ``max_sessions``; #4010 made sessions unlimited for every tier (owner ruling,
# not to be reversed), and the replacement gates bound the REQUEST, not the
# total: the payload's collections are capped (#9425), the pre-write
# ``max_points`` gate is present (#5637) — but a ``points: []`` commit mints
# :Session + transcript :Source + AgentSession :Event and
# ``_count_resource("points")`` matches none of those labels, so that count
# never moves and its gate can never trip. Measured pre-fix: a free-tier key
# looping the endpoint with a fresh ``session_id`` minted unbudgeted nodes
# forever. The only per-key bound on the lane was 300 req/min
# (``RateLimitMiddleware.PATH_LIMITS``) — and a team plan allows 20 keys, so a
# PER-KEY bound multiplies with the number of keys the tenant can mint.
#
# WHY THE UNIT IS BYTES (and the floor is nodes). The unit the owner ruled for
# storage is MB/GB, not nodes (#4495/#5331: "we shouldn't measure 'per node'"),
# and the repo's own cost basis prices one node at ``bytes_per_node`` = 1024
# (``product/pricing.json`` ``cost_basis``; tied to that file by
# ``tests/test_commit_endpoint.py::test_the_node_floor_is_the_pricing_cost_basis``).
# So a request is charged ``max(payload bytes, nodes it will mint × 1024)`` — the
# payload it actually sent, never less than the nodes it will leave behind. That
# floor is what makes the ``points: []`` loop visible at all (its ~1 KB body
# mints ~4 KB of nodes), and the payload term is what stops the reverse bypass:
# ``summary`` / ``story_arc`` carry no field cap (Layer-1 caps content/quote
# only), so without it a commit of a few nodes and an 8 MiB summary would add
# megabytes for a few hundred bytes of budget.
#
# ⚠️ ``OVERRIDES:`` THE ALLOWANCE IS IN BYTES BUT ITS CHARGE CARRIES A
# NODE-COUNT FLOOR (nodes × 1024). #5331 rules the storage UNIT is bytes — "any
# node count × a per-node constant is not the model" — and this keeps the unit:
# the allowance, the comparison and the reported ``used``/``limit`` are all
# BYTES. The floor is a lower bound on the byte charge, not a re-denomination,
# and it exists because the payload alone under-counts exactly the shape #4051
# is about (a ~800-byte body that mints 4 KB of nodes). A lane that deletes it
# by citing #5331 re-opens the hole; the departure is recorded on #4051 itself
# (a comment carrying the same ``OVERRIDES:`` line), which is where a reader
# holding #5331 will look.
#
# WHY NOT ``nodes_written``. The PL4 metering figure (``plan.reconcile.
# net_new``) is points+entities+operators ONLY, so a payload whose ``events[]``
# / ``sources[]`` are large while its points all reconcile as merges meters 0
# while minting a node per entry — the budget would be bypassable by the very
# hole it bounds. The charge is therefore COMPUTED FROM THE PAYLOAD before the
# write (``commit_schema.commit_ingest_charge_bytes``), never read back from
# metering.
#
# WHY IT IS NOT A DECISION REVERSAL. It adds no session cap (#4010 stands), no
# retention/eviction window (#3853 stands), and no node-count ceiling and no
# change to ``max_points``' meaning (#4495/#5331 stand). The enforcement
# instrument is a transient 429 that self-heals in ≤60s — the instrument #5425
# rules for ("we should just have rate-limits and if they want more they need
# to speak with us"), and the same class the lane already answers on this path
# (``RateLimitMiddleware``'s 300/min/key). A throttle DELAYS a capture; it never
# refuses the customer's data.
#
# CALIBRATION (a tuning parameter, not a price): 10 MiB/min/org is roughly one
# free tier's whole node capacity — 10,000 nodes × 1024 B = 9.77 MiB, so the
# allowance is 2.40% larger than that capacity, per minute. An empty
# commit is charged its 4-node floor = 4,096 B (pinned by
# ``tests/test_commit_endpoint.py::test_the_charge_is_the_node_floor_for_a_
# small_payload``), so the allowance admits 2,560 of them per minute —
# 10,485,760 B / 60 s = 174,763 B/s sustained on the cheapest possible loop,
# and the same 10 MiB/min (14,400 MiB = 14.06 GiB/day) on payload-shaped
# traffic. That is well above a real client-side capture loop and far BELOW
# the ~24 MB/min a 20-key team could reach through the per-key buckets alone
# (6,000 req/min × 4,096 B = 24,576,000 B). Override with
# ``TORTOISE_COMMIT_INGEST_BYTES_PER_MIN`` when a real workload argues for a
# different number. A knob set BELOW the largest possible single request does
# not refuse that request for ever: ``commit_ingest_admit`` admits one
# over-sized request per EMPTY window (see its docstring), so the worst case is
# one commit per window — throttling, never an unbreakable retry loop.
#
# RESIDUAL (stated so this is not over-read): it bounds the RATE. A tenant
# writing at the allowed rate forever still grows without limit, and that is BY
# DECISION (retention unlimited, #4010/#3853). The TOTAL bound on the two
# session write lanes is #4051 §4 and turns on ``max_graph_nodes`` vs the
# recorded "storage is free" position — an owner ruling (#4495/#5331), not
# something this lane may take. #4051's own triage names this rate bound the
# only legitimate slice that needs no ruling.
#: The SHIPPED default allowance — the figure the public contract states
#: (``docs/INGEST_CONTRACT.md`` §9, ``docs/capacity.md`` §3: 10 MiB / 60 s / org).
#: Named separately from the resolved constant for ONE reason: the knob below is
#: read at import, and the contract ADVERTISES it — so an operator shell or CI
#: job that exports ``TORTOISE_COMMIT_INGEST_BYTES_PER_MIN`` must not red a test
#: that is asserting the default it never changed. The tests pin THIS constant
#: (so a silent retune of the documented figure still fails) and opt the
#: endpoint check onto it explicitly.
COMMIT_INGEST_DEFAULT_BYTES_PER_MIN = 10 * 1024 * 1024

MAX_COMMIT_INGEST_BYTES_PER_MIN_PER_ORG = max(1, int(
    os.environ.get("TORTOISE_COMMIT_INGEST_BYTES_PER_MIN", "") or
    COMMIT_INGEST_DEFAULT_BYTES_PER_MIN))

# ── Default limits ──────────────────────────────────────────────────────────
# max_points/max_api_keys have NO constant here — they resolve from
# tortoise.pricing.tier_limits (product/pricing.json) so a legacy org without
# stored limits gets pricing-correct caps, never the stale 1000/20 consts that
# contradicted pricing.json (#310 GAP-B, review fix 2).
#
# max_sessions has NO constant here and NO pricing.json field either. The
# flat 1000 was an INHERITED CODE FALLBACK, never a ratified product cap —
# and the reason is checkable, not reconstructed: the plan that carried it
# also designated its OWN canonical limits source, and that source has no
# session field at all. `product/pricing.json` (canonical single source,
# decision 1d: "product/pricing.json ... is canonical; pricing.md is
# doc-generated from it") contains ZERO occurrences of "session" and no
# sessions row in its tier table. What the plan recorded was KEEPING THE
# EXISTING FALLBACK — as a fallback: 05-plan.md:570, "keep flat fallbacks
# (1000/1000) in v1 OR fold into ops_allowance — decision: keep
# points/sessions flat in v1; ops_allowance (write ops) is the billing
# metric", restated at :598 ("points/sessions stay flat 1000/1000 in v1").
# Keeping a fallback is not ratifying the value, and 05-plan.md:18's "human
# gate #2 approved" reads in full "all 8 substeps, coherence CLEAN; human
# gate #2 approved 2026-08-07; decomposed into #568-#578" — it approved the
# plan's coherence to decompose, not a constant inside a tier table. The
# default pre-dates the #329 security commit (f6ca5ebdb), whose scoping doc
# only instructed preserving the existing resource in the shared helper
# (docs/plans/scoping-329-problem.md:17 — a refactor-safety instruction, not
# a cap ratification). It became a production ceiling because the limits
# resolvers substituted the constant as their fallback wherever a stored
# value was absent, and the lenient `if resource == "sessions"` branch in
# enforce_org_limit supplied it to callers whose limits dict lacked the key
# entirely (the MCP capture bridge).
#
# #4010 REMOVES that fallback (the 2026-09-19 correction on the issue
# withdraws the earlier "recorded v1 decision / REOPEN" framing). Sessions
# are UNLIMITED for every tier, and unlike every other limit a STORED
# max_sessions value is deliberately NOT honoured as a cap (see
# resolve_org_limits): a stored 1000 would otherwise keep the org capped
# after the constant was deleted. This removes an unratified fallback that
# should never have been enforcement; it is NOT a reopen of a v1 cap
# decision, because nothing that RATIFIES a cap ever named it — no owner
# ruling, no decision record, no `product/pricing.json` field. Approved docs
# do carry 1000 forward as a default (`git grep -n max_sessions -- '*.md'`);
# carrying a default forward is the inheritance this comment describes, not a
# ratification. The owner confirms he never approved a 1k cap. Stale
# 1000-as-cost-bound framing elsewhere: #4052. The P2-7 billing-metric
# decision is untouched — write-ops remains the billing metric.

# ── Documents cap: DERIVED-CONSTANT (T2-P2a, #1726 Slice 1) ────────────────
# max_documents is DERIVED from max_points with a documented conversion
# factor — deliberately NOT a pricing.json field (a pricing field would ripple
# through tier_limits/_REQUIRED_LIMIT_KEYS and every tier's resolved limits;
# the issue pins the derived-constant option to avoid that KeyError surface).
# Rationale for 10×: docs are content nodes WITHOUT claim extraction or EP
# churn (Sources only, #1726 slice 1) — an order of magnitude cheaper than
# points; the gate still bounds runaway corpus growth.
_DOCUMENTS_FROM_POINTS_FACTOR = 10

_RESOURCE_LIMIT_KEYS = {
    "points": "max_points",
    "api_keys": "max_api_keys",
    # #4010: the key is still carried so the resolved dict holds an EXPLICIT
    # None for sessions ("present but unlimited") rather than a missing key
    # (which is fail-closed). No constant ever supplies a value for it.
    "sessions": "max_sessions",
    "users": "max_users",
    "graphs": "max_graphs",
}


#: WHERE a resource's count is READ — the ONE declaration of the split, derived
#: from by `_count_resource`'s branch AND by every caller that must know which
#: graph a count reads (#4051).
#:
#: These three are counted in the CONTROL PLANE (the registry / Supabase seam):
#: api keys, memberships and graph rows. They are NOT tenant-graph counts, so a
#: caller gating them must pass no data SDK — building one would be pure cost on
#: the key-mint path.
REGISTRY_SCOPED_RESOURCES = frozenset({"api_keys", "users", "graphs"})

#: The resources whose cap is DERIVED from another limit rather than read
#: through a `_RESOURCE_LIMIT_KEYS` entry — gate-able, but deliberately absent
#: from that map so no pricing.json field is implied (a `max_documents` field
#: would ripple through `tier_limits` / `_REQUIRED_LIMIT_KEYS` and every tier's
#: resolved limits, #1726). `enforce_org_limit` handles each of these in its own
#: branch BEFORE the pricing-keyed generic path.
#:
#: ⛔ THE DECLARATION IS THE DISPATCH, and `enforce_org_limit`'s allow-list
#: guard reads it: a derived branch for a resource that is NOT named here is
#: refused as `unknown quota resource` before it can run. Do not add a derived
#: branch without adding its resource here — the guard turns that omission into a
#: loud fail-closed 500 rather than a silent regression of #4051 (see
#: `GATEABLE_RESOURCES` for why silence is the failure mode).
DERIVED_CAP_RESOURCES = frozenset({"documents"})

#: EVERY resource this module will gate: the pricing-keyed ones plus the derived
#: caps. `enforce_org_limit` refuses anything outside it (allow-list, deny by
#: default) BEFORE any branch can accept it.
#:
#: That guard is what keeps the two halves below honest. Before it, the universe
#: was a pair of hand-written literals — this derivation's trailing `{"documents"}`
#: and the `resource == "documents"` test in the branch that handles it — so a
#: SECOND derived cap could be added to `enforce_org_limit` and be fully
#: gate-able while never joining the declaration. It would then fall out of
#: `TENANT_GRAPH_RESOURCES`, `hosted_api._gate_sdk_for` would return `None` for
#: it, `_count_resource` would count the org's DEFAULT graph, and a graph-bound
#: key would again be gated on a graph it does not write — #4051's own defect,
#: re-armed with nothing red (measured on the round-3 review: a `vectors` cap
#: derived from `max_points` gated through the default graph and all four new
#: tests passed).
GATEABLE_RESOURCES = frozenset(_RESOURCE_LIMIT_KEYS) | DERIVED_CAP_RESOURCES

#: The resources whose count reads the TENANT GRAPH — i.e. `_count_resource`'s
#: catch-all branch. **DERIVED, never enumerated**: the truthful set is "every
#: gate-able resource, minus the registry-scoped ones", so a resource added to
#: either `_RESOURCE_LIMIT_KEYS` or `DERIVED_CAP_RESOURCES` enters it
#: automatically.
#:
#: This exists so no caller can hand-copy the set and silently return to the
#: #4051 defect on the next resource added: `hosted_api._gate_sdk_for` must count
#: the graph a write will OPEN for every resource in here, and `None` (the
#: control plane, or the org's DEFAULT graph) for the rest. A literal in
#: `hosted_api` equalled this set only on the day it was written — the drift
#: class this constant removes (the same "constant living in hosted_api" shape
#: that hid the shared #5425 gate, see the note above).
TENANT_GRAPH_RESOURCES = GATEABLE_RESOURCES - REGISTRY_SCOPED_RESOURCES


# #4614: the machine-readable CATEGORY of a quota refusal — the one value a
# caller branches on. The message text is for humans only; nothing may key on
# it (the clients ship independently of the server's wording).
QUOTA_REFUSAL_CODE = "quota_exceeded"

#: #10136: the machine-readable category for a stored limit that is present but
#: cannot be read as a number. A data fault, never a silent pricing fallback.
QUOTA_LIMIT_UNREADABLE_CODE = "quota_limit_unreadable"


#: #5425 owner ruling (2026-10-08): "we should just have rate-limits and if they
#: want more they need to speak with us". The route for a customer at a ceiling
#: is a CONVERSATION, so every refusal that tells them about a limit must also
#: tell them they can talk to us. It lives HERE, in the leaf module both the REST
#: layer and the quota gate import, because `quota` is a leaf by contract
#: (``quota must not import hosted_api``) — while the constant living in
#: ``hosted_api`` is precisely why the shared gate below was missed (#5425
#: review round 1). ONE constant, so the surfaces cannot drift apart (#1611).
LIMIT_CONTACT = " Need more? Contact support@premiselabs.co."

#: The canonical customer Billing & Usage destination (#18102). It is carried as
#: a STRUCTURED field on real Free-plan refusals so an agent can point the user
#: at the one-click upgrade path, and appears in the refusal copy beside the
#: #5425 support route.
BILLING_URL = "https://app.premiselabs.co/#/billing"


def _is_free_plan(tier: object) -> bool:
    """True only for the named Free tier; anon and paid tiers never nudge."""
    return isinstance(tier, str) and tier.strip().lower() == "free"


#: Refusal resources whose ceiling an upgrade cannot lift (request-size/budget
#: caps). They share the refusal factory but are never plan-billing nudges.
_NON_BILLABLE_RESOURCES = frozenset({"value_budget"})

#: Tier-gated features no purchase by the caller can lift. `team_join` compares
#: the TARGET organization's tier while the billing page upgrades the caller's
#: own workspace, so the link would sell a plan that leaves the gate shut.
_NON_BILLABLE_FEATURES = frozenset({"team_join"})


def _feature_billable(feature: str | None) -> bool:
    """False when no purchased plan can lift *feature* (see the two cases above)."""
    if not feature:
        return True
    if feature in _NON_BILLABLE_FEATURES:
        return False
    try:
        from tortoise.pricing import feature_purchasable
        return feature_purchasable(feature)
    except Exception:  # a pricing-artifact fault must not drop an approved nudge
        return True


def _number_text(value: object) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _free_plan_billing_text(message: str, *, used: int | float | None = None,
                            limit: int | float | None = None) -> str:
    """Append the approved immediate Free-limit billing path (#18102).

    Only real Free-plan quota/tier gate refusals reach this helper; server
    faults, request-size caps, abuse throttles, anonymous and paid plans do not.
    """
    text = (message or "").rstrip()
    if BILLING_URL in text:
        return text
    if used is not None and limit is not None:
        used_text, limit_text = _number_text(used), _number_text(limit)
        if f"{used_text} of {limit_text}" not in text:
            if text and text[-1] not in ".!?":
                text += "."
            text += f" Current usage: {used_text} of {limit_text}."
    if text and text[-1] not in ".!?":
        text += "."
    return text + f" Upgrade at {BILLING_URL}."


def with_limit_contact(message: str) -> str:
    """Terminate ``message`` as a sentence and append the #5425 contact path.

    The seam exists because appending a fragment by hand gets the PUNCTUATION
    wrong: a message that does not end a sentence renders as
    ``"...upgrade to invite more Need more? Contact support@premiselabs.co."``
    — malformed customer-facing prose that the source guard cannot see, because
    the guard can only check that the constant was *mentioned*. 15 of the 22
    call sites were in exactly that state. Making the join impossible to get
    wrong by hand is cheaper than fixing 15 strings and hoping the 16th is not
    added by hand later.
    """
    text = (message or "").rstrip()
    if text.endswith(LIMIT_CONTACT):
        return text
    if text and text[-1] not in ".!?":
        text += "."
    # NB: the one place in this module that must NOT route through the seam it
    # defines — the source-rewrite that introduced the seam rewrote it into a
    # recursive call, which is exactly why the guard below asserts the seam is
    # a terminal append and not a self-call.
    return text + LIMIT_CONTACT


class RefusalPayload(dict):
    """The structured 402 ``detail`` — a dict that STRINGIFIES to its message.

    #4614: the payload must survive as a structured object (REST returns it as
    the 402 ``detail`` and callers branch on ``code``), but the MCP capture twin
    reads ``getattr(e, "detail", ...)`` and stringifies it. It cannot be fixed
    there: the change would land inside a registered tool's handler and red
    ``surface-guard`` (CONTRIBUTING: *"Add response fields in the SDK or
    assembly layer, not inside a tool function"*). Answering the human message
    from ``__str__`` fixes every ``str(detail)`` consumer at the assembly layer
    instead, while ``json.dumps`` (and therefore FastAPI) still serializes it as
    a JSON object.
    """

    def __str__(self) -> str:
        message = self.get("message")
        return message if isinstance(message, str) else super().__str__()


class QuotaExceededError(Exception):
    """Org is at/over its resource limit — the write must be rejected (402).

    #4614: the refusal carries the STRUCTURED facts of the refusal —
    ``resource``, ``used``, ``limit``, and (for the capture points gate)
    ``estimate`` — because a refusal that exists only as prose is not a
    distinguishable state: every consumer is pushed onto matching the message
    text, and our own clients are documented as forbidden from doing exactly
    that (``capture_spool.classify_failure``: *"a capacity/billing refusal is
    a category, not a string"*). ``quota_refusal_payload`` turns these fields
    into the house structured-detail shape (#2789, `_one_free_org_detail`);
    the prose survives as that payload's ``message``, so a human reader loses
    nothing.

    Every field is optional and keyword-only: a raise site that knows only its
    message (``QuotaExceededError("…")``) still works and yields a payload
    without numbers — the dashboard already falls back to ``/v1/team``'s
    allowance when a refusal carries none. Do NOT populate a field by
    re-counting: the values must be the ones THIS gate compared.

    ``code`` lives on the EXCEPTION rather than at each raise site, so a
    generic ``except QuotaExceededError: payload(e)`` cannot mislabel a
    subclass's refusal as the base category — ``CohortCostCapExceeded``
    overrides it, and a spend-cap refusal must not read as a plan-limit one
    (the same one-contract rule the payload exists to enforce).
    """

    def __init__(self, message: str, *, resource: str | None = None,
                 # ``used`` AND ``limit`` are `int | float` on purpose: both
                 # carry the figures the gate COMPARED, and a banded dimension
                 # compares at a fractional hard stop (77 × 1.5 = 115.5), so the
                 # threshold reported is fractional too. Integral figures still
                 # arrive as ints, so existing payloads are unchanged
                 # (#13102: `int()` had silently floored `used`, and `limit`
                 # reported the 1.0x cap while the gate refused at that stop).
                 used: int | float | None = None,
                 limit: int | float | None = None,
                 estimate: int | None = None,
                 estimated: bool | None = None,
                 code: str = QUOTA_REFUSAL_CODE,
                 extra: dict | None = None) -> None:
        super().__init__(message)
        self.resource = resource
        self.used = used
        self.limit = limit
        self.estimate = estimate
        # #5331: ``estimated`` marks a refusal decided from a SAMPLING estimate
        # (the graph byte meter). Omitted (None) by every raise site that knows
        # its figure is exact, so the payload keeps its shape — a refusal may
        # not present an estimate as exact, and may not claim precision either.
        self.estimated = estimated
        self.code = code
        # Structured payload fields a specialised refusal adds beyond the
        # quota numbers (e.g. tier `feature`/`current_tier`, free-org `org_id`).
        self.extra = dict(extra or {})


class QuotaCheckError(Exception):
    """Quota counting/config failed — fail closed (500/503), never pass.

    #10136: an unreadable stored limit carries `field` and `code` so a caller
    (the auth wrapper) can return a structured refusal that NAMES the field
    rather than a bare "Auth error".
    """

    def __init__(self, message: str, *, field: str | None = None,
                 code: str | None = None) -> None:
        super().__init__(message)
        self.field = field
        self.code = code


class OrgNotFoundError(QuotaCheckError):
    """The resolver has no RECORD for this org — a STATE, not a fault (#9567).

    Still a :class:`QuotaCheckError`, so every existing caller keeps its exact
    fail-closed behaviour: where the resolved limits dict IS the answer ("what
    may this org do?"), a missing org must be refused, and it still is.

    The subclass exists for the ONE caller that only AUGMENTS a dict it was
    already given (:func:`tortoise.allowance_gate.carry_resolved_allowances`, at
    the REST seam). There the consumer's own auth read is authoritative and the
    resolver can only ADD an allowance — so "this org has no row" cannot arm a
    cap (the gate's declared default is "absent key = unconfigured"), while "the
    read failed" is our own fault and IS refused. Collapsing the two reported a
    tenant's well-defined absence as a 500 on every gated door, which is the
    over-block the module's own ``#3981`` note rules out for OUR bookkeeping —
    and the same absence was UNLIMITED on every door that skips the fill, so the
    one state had two answers depending on the door. Canonical error-code
    guidance (AIP-193) draws the same line: NOT_FOUND is a state the caller can
    act on; UNAVAILABLE is the fault that must refuse.
    """


def coerce_limit(value, field: str, *, default: int | None = None,
                 org_id: str | None = None) -> int | None:
    """Coerce a stored org limit to a pinned int, or refuse it by field name.

    #10136: the ONE coercion helper for every stored-limit reader (resolvers
    and writers). Missing (``None``) legitimately falls back to ``default``
    (the pricing tier default, or ``None`` = unlimited); a PRESENT value that
    cannot be read as an int is a DATA FAULT and is refused as a
    :class:`QuotaCheckError` naming the field, logged at ERROR — never a bare
    TypeError/ValueError and never a silent pricing fallback.
    """
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        # Omit org_id and raw value from the log line (CodeQL clear-text-logging
        # surface; calling handlers already log request/org context on error).
        _logger.error(
            "quota limit unreadable (fail-closed): field=%s value_type=%s",
            field, type(value).__name__)
        raise QuotaCheckError(
            f"team limit {field} unreadable ({value!r})",
            field=field, code=QUOTA_LIMIT_UNREADABLE_CODE) from None


#: Pre-Option-B stored tier defaults for tiers whose ``max_api_keys`` is now
#: ``None`` (unlimited, #14245 2026-12-18). Registry ``:Team`` rows written
#: before Option B still carry these literal integers; upgrading them to
#: ``None`` on read uncaps existing Builder (``pro``) and ``team`` orgs
#: immediately while honoring explicit non-default per-org overrides (e.g. 0/1)
#: and still failing closed via :func:`coerce_limit` on corrupt non-int values.
_LEGACY_UNLIMITED_KEY_CAPS: dict[str, int] = {
    "pro": 10,
    "team": 20,
}


def resolve_max_api_keys(stored, *, tier: str, default: int | None,
                         org_id: str | None = None) -> int | None:
    """Resolve ``max_api_keys`` for a registry org row.

    Validates ``stored`` via :func:`coerce_limit` (corrupt values still fail
    closed as :class:`QuotaCheckError`), then upgrades retired pre-Option-B
    tier defaults (``pro=10``, ``team=20``) to ``None`` whenever the tier's
    current default is ``None`` (unlimited).
    """
    val = coerce_limit(stored, "max_api_keys", default=default, org_id=org_id)
    if default is None and val == _LEGACY_UNLIMITED_KEY_CAPS.get(tier):
        return None
    return val


def quota_refusal_payload(exc: QuotaExceededError) -> dict:
    """The structured 402 ``detail`` for a quota refusal (#4614).

    House shape — a dict whose ``code`` drives client branching and whose
    ``message`` is the human sentence — matching ``_one_free_org_detail``
    (#2789) and the ``SUSPENDED`` detail (#308 R5). The quota refusal was the
    surviving instance of the contract #2789 abandoned: a bare string, so
    every consumer had to prose-match (`website/apps/dashboard/src/
    upsellGate.js` records that workaround).

    Only fields the raise site actually knew are emitted: a fabricated
    ``used``/``limit`` would be worse than an absent one. The ``code`` is read
    off the exception (never assumed here) so a subclass's category survives a
    generic caller.
    """
    payload: dict = RefusalPayload({
        "code": getattr(exc, "code", None) or QUOTA_REFUSAL_CODE,
        "message": str(exc),
    })
    for key in ("resource", "used", "limit", "estimate", "estimated"):
        value = getattr(exc, key, None)
        if value is not None:
            payload[key] = value
    for key, value in getattr(exc, "extra", {}).items():
        payload[key] = value
    return payload


def limit_refusal(message: str, *, code: str | None = None,
                  resource: str | None = None,
                  used: int | float | None = None,
                  limit: int | float | None = None,
                  estimate: int | None = None,
                  estimated: bool | None = None,
                  feature: str | None = None,
                  current_tier: str | None = None,
                  tier: str | None = None,
                  **extra: object) -> QuotaExceededError:
    """The ONE constructor for an over-limit refusal (#7711).

    The #5425 contact path is applied HERE, by construction: call sites pass the
    plain customer sentence (plus any figures the gate compared), so an
    over-limit refusal built through this factory cannot omit the human route.
    Budgets, quotas, tier entitlements and member caps share this entry point —
    call sites no longer call ``with_limit_contact`` themselves.

    Returns a :class:`QuotaExceededError`; ``str(exc)`` is the routed prose and
    ``quota_refusal_payload(exc)`` is the structured 402 detail. ``feature``
    selects the ``tier_required`` category and carries the gated feature name.

    ``tier`` (or ``current_tier`` on entitlement refusals) is the resolved plan
    tier. Only a confirmed ``free`` tier adds the canonical ``billing_url`` and
    the immediate upgrade sentence (#18102); anonymous, paid, and non-billable
    resources keep the existing refusal shape untouched.
    """
    if feature is not None:
        code = code or TIER_REQUIRED_CODE
        extra = {**extra, "feature": feature}
        if current_tier is not None:
            extra["current_tier"] = current_tier
    plan_tier = tier if tier is not None else current_tier
    if (_is_free_plan(plan_tier) and resource not in _NON_BILLABLE_RESOURCES
            and _feature_billable(feature)):
        message = _free_plan_billing_text(message, used=used, limit=limit)
        extra = {**extra, "billing_url": BILLING_URL}
    return QuotaExceededError(
        with_limit_contact(message),
        resource=resource, used=used, limit=limit,
        estimate=estimate, estimated=estimated,
        code=code or QUOTA_REFUSAL_CODE,
        extra=extra or None,
    )


#: The 402 ``code`` for a TIER-ENTITLEMENT refusal (#5208): the current plan
#: does not include the feature, and the relief is an upgrade. Deliberately not
#: ``quota_exceeded`` — a quota refusal's relief is to free capacity (remove a
#: member, revoke a key) and an entitlement's is to pay more, so a caller
#: branching on ``detail.code`` must be able to tell them apart without
#: matching prose. ONE code for the whole class, never one per feature: a
#: client answers "is this an upgrade prompt?" from the code and reads
#: ``feature`` for WHAT is gated, while a code per feature would force every
#: client to carry a growing allowlist that fails open the day a gate is added.
TIER_REQUIRED_CODE = "tier_required"


def tier_required_payload(message: str, *, feature: str,
                          current_tier: str | None = None) -> RefusalPayload:
    """The structured 402 ``detail`` for a tier-entitlement refusal (#5208).

    House shape, as #4614 / #2789: ``code`` drives client branching, ``message``
    is the human sentence the door emitted before. ``feature`` names WHAT is
    gated (a stable snake_case token — ``invites``, ``hourly_backups``, …), so
    a UI can render the right copy without parsing the sentence.

    ``current_tier`` is the tier value THIS gate compared (the caller's plan on
    an invite gate, the target org's tier on a join-side gate) — omitted when
    the raise site did not know it, because a
    fabricated tier is worse than an absent one. It is deliberately NOT named
    ``tier``: a field named ``tier`` beside a code named ``tier_required`` reads
    as the tier the caller must BUY, and the two are different facts.
    """
    return quota_refusal_payload(limit_refusal(
        message, feature=feature, current_tier=current_tier))


def member_limit_payload(message: str, *, used: int | None = None,
                         limit: int | None = None) -> dict:
    """The structured 402 ``detail`` for a MEMBER-CAP refusal (#5208).

    The member cap IS the ``users`` quota (``enforce_org_limit(..., "users")``
    already answers this shape), so it reuses ``quota_exceeded`` with
    ``resource="users"`` rather than minting a second code for one resource —
    the entitlement gate that sits beside it is the one that needs its own code
    (``tier_required``), because its remedy is the opposite one.

    No ``tier`` kwarg on purpose (#18102): the accept-side seat caps are
    another org's ceiling, where a nudge must never appear, and the invite-mint
    caps are a paid Builder org whose remedy is the plan grid — no call site
    has a confirmed Free plan to link from.
    """
    return quota_refusal_payload(limit_refusal(
        message, resource="users", used=used, limit=limit))


def encode_plan_block(limits: dict | None, resource: str = "points",
                      used: int | None = None) -> dict:
    """One resource's headroom for an account READ — the #10015 reply block.

    The ONE encoding of the answer ``enforce_org_limit`` acts on, so a caller
    can ask "how full is my plan?" and see the SAME states the gate
    distinguishes. There are three of them, and collapsing any two is the
    defect this function exists to prevent:

    Row 2 is ``resolve_org_limits``' documented contract: a key that is PRESENT
    with ``None`` means unlimited — ``billing.apply_limits`` writes NULL for
    exactly that, and ``enforce_org_limit`` skips on it. Rows 3 and 4 are the
    two shapes the gate REFUSES (a missing key is fail-closed, ``#310 GAP-B``;
    an unreadable one is refused with the field named, ``#4051``). On a READ
    neither is an exception — the caller is not writing — but neither may
    become a number or a ``None`` either, because **``None`` reads as
    unlimited**. So the key is OMITTED: the one encoding that cannot be
    mistaken for a cap somebody granted. A fabricated ``None`` here would tell a
    capped org it has no cap.

    ⛔ ``limits.get(key)`` must never decide this: it collapses rows 3 and 4
    into row 2, turning "we could not read your limit" into "you have no
    limit" — a fail-open on a money surface. The presence test is the point,
    and it is pinned by ``tests/test_10015_organisation_account.py``.

    A ``bool`` is an ``int`` subclass, so ``True`` encodes as a cap of 1 — which
    is what the gate ENFORCES (it coerces with ``int()`` and has no bool guard),
    and the read mirrors the gate rather than inventing a fourth state.

    ``used`` is the count the gate would compare (``count_org_usage``), or
    ``None`` when it could not be read — never a false ``0`` (#4331: a failed
    read is not a genuine zero). ``at_cap`` is emitted only when it can be
    KNOWN: it is the gate's own predicate (``used >= limit``, the comparison in
    ``enforce_org_limit``), and for an unlimited resource it is a true ``False``
    rather than an absence, because "no cap" does answer the question. An
    unknown ``used`` under a bounded limit omits it — ``False`` there would be
    the falsely reassuring answer #4331 forbids on ``/v1/team``.
    """
    key = _RESOURCE_LIMIT_KEYS.get(resource)
    if key is None:
        # ⛔ NOT the gate's refusal — `enforce_org_limit` DOES serve the DERIVED caps
        # (`documents`: `max_points × _DOCUMENTS_FROM_POINTS_FACTOR`,
        # `DERIVED_CAP_RESOURCES`). This encoder covers the resources whose cap is a plain
        # key in the limits dict, which is every resource the account read reports today
        # (`points`); a derived cap needs its own branch here before it can be encoded, and
        # guessing one would be how the two surfaces drift apart. So the two cases get two
        # messages: naming a derived cap "unknown" would tell the next reader the gate
        # does not enforce it.
        if resource in DERIVED_CAP_RESOURCES:
            raise QuotaCheckError(
                f"{resource!r} has a DERIVED cap, which this encoder does not build yet "
                "— the write gate DOES enforce it, so it must be "
                "encoded from `max_points` rather than refused as unknown"
            )
        raise QuotaCheckError(f"unknown quota resource: {resource!r}")
    block: dict = {
        "resource": resource,
        "used": int(used) if used is not None else None,
    }
    if limits is None or key not in limits:
        # No org context, or the limit is not present at all. Rows 3-4 above.
        return block
    limit = limits[key]
    if limit is None:
        block["limit"] = None
        block["at_cap"] = False
        return block
    try:
        limit = int(limit)
    except (TypeError, ValueError, OverflowError):
        # Same class the gate refuses (`int(float('inf'))` included).
        return block
    block["limit"] = limit
    if block["used"] is not None:
        block["at_cap"] = block["used"] >= limit
    return block


def derived_tier(org_row: dict) -> str:
    """Effective tier for an org row — the #1082 anon-ceiling derivation.

    A zero-email (anonymous) org whose owner membership has NO linked
    user_id runs the reduced ``anon`` tier until it is claimed (#1082 PR1
    links the verified OAuth identity to the owner row; claim raises the
    org to ``free``). The predicate is membership-based
    (``is_anon_org``) — NEVER the ``teams.email IS NULL`` proxy, which
    misclassifies reg- orgs (email set at mint, owner user_id still NULL)
    and legacy real-user rows.

    Registry mode: NO-OP (raw tier) — the anon ceiling is Supabase-mode
    only in v1 (selfhost is operator-controlled, not a farm surface).

    NOTE: distinct from billing.effective_tier(org, now) (grace-period
    logic) — do not merge the two predicates. They are COMPOSED at the
    resolution sites (derived_tier for the anon ceiling, then
    billing.effective_tier for the past_due grace lapse, #8893).

    Args:
        org_row: the orgs row / Org dict (must carry ``tier`` and,
            for Supabase mode, ``id``).
    Returns:
        The effective tier string.
    """
    tier = org_row.get("tier") or "free"
    org_id = org_row.get("id") or org_row.get("org_id")
    if not org_id:
        return tier
    try:
        from tortoise.supabase_control import (  # noqa: I001
            get_control_plane, is_anon_org, is_supabase_enabled,
        )
        if not is_supabase_enabled():
            return tier  # registry mode: no-op
        cp = get_control_plane()
        if tier == "free" and is_anon_org(cp, org_id):
            return "anon"
        return tier
    except Exception:
        # Fail-open to the stored tier on control-plane read errors — the
        # anon ceiling is a protection posture, never a reason to 500 the
        # auth path.
        return tier


def _arm_graph_storage(limits: dict, tier: str) -> dict:
    """Arm the per-ACCOUNT graph-storage cap on ``limits`` when the tier has one.

    ``#13084``. This is the ONE place the cap enters a resolved limits dict, so
    ``carry_resolved_allowances`` reaches every surface (REST's
    ``hosted_api._check_org_limit`` and MCP's ``_enforce_quota`` both fill from
    ``ALLOWANCE_KEYS``) without a second edit — the seam #9567 D12 built.

    ⛔ THE NUMBER COMES FROM THE ARTIFACT, never from this file. The derivation
    is ``docs/architecture/SEARCH-ARCHITECTURE.md`` §8, and ⚠️ it is NOT
    "the tier's 30 % target ÷ a per-GB rate" — that shortcut reproduces solo
    and nothing else (#13102 F4), because the shared project line is part of the
    same budget and the window must be solved together with it:

        provisioned MB  p = (0.30·P − R_record) ÷ (R_ram + R_shared)
        hot window        = 0.75 · p
        solo $19 → 77 MB · pro $25 → 102 MB · team $149 → 615 MB

    where every ``R`` is a rate printed on the vendor's own card — §8 gives the
    symbolic form. ⛔ The per-GB cost basis those rates imply is internal
    business material and is NOT restated here and NOT a default to fall back
    on (#15536/#15605; ``finance-accounting/model/pricing-cost-basis.md``).

    Decimal MB, the meter's own unit, so no MiB/MB factor is applied (that mix
    is the measured 3.77x error class). The key NAME is read from the
    artifact's declared dimension too, for the same reason: two spellings of
    one allowance is how an arming edit silently lands on a key the gate never
    reads.

    ⚠️ WHAT THESE NUMBERS ARE. The artifact records them as **OWNER-CONFIRMED**
    (Option B, 2026-12-18; ``billing.storage._included_amounts_status``):
    solo 75 MB, pro 100 MB, team 600 MB. Any future revision lands in the
    artifact without a code change here.

    ⛔ ``free``/``anon`` ARE LEFT UNARMED, and that is a deliberate DEPARTURE
    from a recorded figure, not an omission and not an unpopulated one. The
    artifact carries ``0`` for their hot window as a STATED amount
    (``billing.storage._included_amounts_status``: *"Free/anon are the
    exception: hot capacity 0 is stated by the decision record"*, and
    ``docs/architecture/SEARCH-ARCHITECTURE.md`` §8 tabulates their window
    target as 0). It cannot be armed as a cap: the gate's rule is
    ``used >= allowance``, so a 0 would refuse EVERY gated write — including the
    very first byte — on a tier that still grants a graph. The amount is
    therefore omitted here (absent key = unconfigured = unlimited, and the
    dimension keeps being metered by its own writer), and the gate declares the
    same rule defensively as ``zero_means_unarmed`` (an EXACT zero only; a
    negative is a fault and refuses).
    """
    from tortoise.pricing import storage_dimensions, storage_limits

    key = storage_dimensions()["graph_storage"]["allowance_key"]
    value = storage_limits(tier)[key]
    if value is None:
        return limits
    try:
        mb = int(value)
    except (TypeError, ValueError, OverflowError) as e:
        # FAIL CLOSED on an unreadable amount: a hand-edited artifact value we
        # cannot read must not silently disarm a cap (the mirror of the
        # resolver's own #4051 rule).
        raise QuotaCheckError(
            f"pricing.json tier {tier!r} {key} is unreadable ({value!r})") from e
    if mb > 0:
        limits[key] = mb
    elif mb < 0:
        # ⛔ A NEGATIVE AMOUNT IS NOT THE UNSET SENTINEL. The artifact marks
        # "unset" with ``0`` (free/anon, deliberately unarmed); a negative is a
        # corrupt figure, and folding it into "unset" would silently leave a
        # PAID tier UNCAPPED on the enforcement path while the money path
        # (``metering.storage_overage_cost_usd`` -> ``_number``) raises
        # ``ValueError`` on the same value — one corrupt input, two opposite
        # answers (#13102 review, P3). Fail the way the unreadable branch above
        # already fails.
        raise QuotaCheckError(
            f"pricing.json tier {tier!r} {key} is negative ({value!r}) — an "
            f"unset amount is 0, never a negative figure")
    return limits


def extraction_overage_available(org_id: str) -> bool:
    """Paid processing beyond the included amount requires the #14245 ledger.

    When the credit ledger is armed, it owns paid overage (balance, cap and the
    monthly allowance): `quota._arm_extraction` must not ALSO install a hard
    `max_extraction_tokens` cap that would pause at the included allowance and
    never reach the wallet.
    """
    from tortoise.credit_ledger import paid_cap_armed
    from tortoise.supabase_control import is_supabase_enabled

    return bool(org_id) and paid_cap_armed() and is_supabase_enabled()


def _arm_extraction(limits: dict, tier: str) -> None:
    """Keep the document budget available independently of capture rollout."""
    from tortoise.env_truthy import env_flag
    from tortoise.pricing import extraction_limits

    plan = extraction_limits(tier)
    monthly = plan["is_monthly"]
    limits["_extraction_token_allowance"] = plan["max_extraction_tokens"]
    limits["_extraction_is_monthly"] = monthly
    if monthly and (
        not env_flag("TORTOISE_ARM_PAID_EXTRACTION_CAP", False)
        or extraction_overage_available(limits["org_id"])
    ):
        return
    limits["max_extraction_tokens"] = plan["max_extraction_tokens"]


def resolve_org_limits(org_id: str) -> dict:
    """Resolve an org's limits from the control plane.

    Supabase mode (post-#669 flip): the orgs row via the service-role
    seam — the registry is DELETED and querying it would auto-recreate the
    empty graph (post-flip verification finding, #669). Registry mode: the
    Org node, as before.

    Missing Org → :class:`OrgNotFoundError` (a ``QuotaCheckError`` subclass, so
    fail-closed everywhere it is consumed; the auth layer should guarantee
    key→org mapping). The subclass lets a caller that only AUGMENTS an
    already-authoritative dict tell "no record" (a state — nothing to carry)
    from "the read failed" (a fault it must refuse).

    CONTRACT (the return shape every caller must honour, #310 GAP-B / #4010):
    the returned dict carries EVERY value of ``_RESOURCE_LIMIT_KEYS``. A key
    that is PRESENT with value ``None`` means UNLIMITED (sessions is always
    this, for every tier — #4010); a MISSING key is fail-closed in
    ``enforce_org_limit`` (``QuotaCheckError`` → HTTP 500) for every resource
    EXCEPT the derived ``documents`` cap, whose branch reads ``max_points``
    through ``limits.get`` and therefore SKIPS an absent key (an absent key and
    an explicit ``None`` are indistinguishable there — this resolver always
    emits the key, so the case is unreachable from here; #4051).
    A missing ATTRIBUTE on the row/column is resolved to a value here — it
    never leaves the key absent. (The pre-#4010 rule of the same shape was
    "missing attributes → defaults"; sessions has no default any more.)
    """
    if not org_id:
        raise QuotaCheckError("resolve_org_limits requires a org_id")
    from tortoise.supabase_control import (  # noqa: I001
        _QUOTA_SELECT,
        # #13998: ONE ordered ladder, imported rather than re-spelled here
        # (`_ORG_ADDITIVE_TIERS` in supabase_control, newest migration first). It
        # carries BOTH columns that ride `_QUOTA_SELECT` beyond the base set —
        # the #13998 capacity-notice mark and #2406's onboarding marker — so a
        # schema one migration behind degrades just the new column instead of
        # 400ing every rung down to the terminal base-only read (#1832's class).
        # Pinned by
        # `tests/test_13998_capacity_notice.py::test_every_quota_select_ladder_uses_the_one_shared_tuple`.
        _ORG_ADDITIVE_TIERS,
        _orgs_row_fail_soft,
        get_control_plane, is_supabase_enabled,
    )
    if is_supabase_enabled():
        # #1859 P3-2 review (P2): route through the #1096 fail-soft seam —
        # the max_points column (20260817000001) is ADDITIVE; a direct
        # select 400s on a schema one migration behind, which would turn a
        # degrade-to-tier-defaults into a hard failure. Same additive
        # ladder as resolve_api_key / _session_user_org, newest migration
        # dropped FIRST — incl. the #2040 marker tier so a schema missing
        # only the marker column degrades just the marker (quota keeps
        # reading max_points; a missing tier would 400 every rung down to
        # the terminal base-only read → hard failure on drift, the exact
        # #1832 class).
        row = _orgs_row_fail_soft(
            get_control_plane(), org_id, select=_QUOTA_SELECT,
            additive_tiers=list(_ORG_ADDITIVE_TIERS),
        )
        if row is None:
            raise OrgNotFoundError(
                f"Team {org_id!r} not found in control plane")
        # #1082 PR2: the anon ceiling is tier-DERIVED at resolution — an
        # unclaimed zero-email org (owner user_id NULL) resolves to the
        # reduced ``anon`` tier until claimed, then lifts to free. The row
        # needs its ``id`` for the is_anon_org predicate (already have
        # org_id).
        row = {**row, "id": org_id, "tier": derived_tier({**row, "id": org_id})}
        base_tier = row.get("tier") or "free"
        # #8893: lazy grace resolution — past_due past grace_until degrades
        # the EFFECTIVE tier to free. The stored quota columns were written at
        # the paid tier by apply_limits, so a degraded resolve must override
        # them read-time with the free tier's caps (same shape as anon below)
        # or the degrade would never bind.
        from tortoise.billing import effective_tier
        tier = effective_tier({**row, "tier": base_tier})
        if base_tier == "anon" and tier == "free":
            # #8893: the grace degrade must never lift the anon ceiling.
            tier = base_tier
        grace_degraded = tier != base_tier
        from tortoise.pricing import tier_limits
        lim = tier_limits(tier)
        # #1082 PR2: when the derived tier is anon, the STORED quota columns
        # (minted at free values by agent_signup/register) are overridden
        # read-time with the reduced anon caps — an unclaimed zero-email
        # org must never bind at free limits (indicator 4).
        anon_override = tier == "anon"
        cap_override = anon_override or grace_degraded
        # Mirror the registry shape EXACTLY (review P2, PR #911): NULL
        # max_users/max_graphs = UNLIMITED (Team tier) — preserve None,
        # never substitute pricing defaults (enforce_org_limit treats an
        # explicit None limit as unlimited; substituting finite caps would
        # hard-cap legacy/migrated rows). max_points override (GAP-B,
        # 20260817000001) takes precedence over graph_size_cap (the
        # fallback), then pricing; max_api_keys falls back to pricing.
        # #4010: max_sessions is UNLIMITED for every tier — no pricing field,
        # no constant, and (deliberately) no stored value honoured as a cap.
        # The Supabase orgs row has no max_sessions column at all, so there is
        # nothing to read even if we wanted to.
        mu = row.get("max_users")
        mg = row.get("max_graphs")
        # #1859 P3-2: max_points column (points-cap override, migration
        # 20260817000001) takes precedence; graph_size_cap is the legacy
        # fallback (GAP-B); pricing last — mirrors import_org.
        mp = row.get("max_points")
        if mp is None:
            mp = row.get("graph_size_cap")
        out = {
            "org_id": org_id, "tier": tier,
            "max_users": (
                coerce_limit(lim["max_users_per_team"], "max_users",
                             org_id=org_id)
                if cap_override else
                coerce_limit(mu, "max_users",
                             default=None, org_id=org_id)),
            "max_graphs": (
                coerce_limit(lim["max_graphs_per_team"], "max_graphs",
                             org_id=org_id)
                if cap_override else
                coerce_limit(mg, "max_graphs",
                             default=None, org_id=org_id)),
            "max_points": (
                coerce_limit(lim["max_graph_nodes"], "max_points",
                             org_id=org_id)
                if cap_override else
                coerce_limit(mp, "max_points",
                             default=lim["max_graph_nodes"], org_id=org_id)),
            "max_api_keys": lim["max_api_keys"],
            "max_sessions": None,
        }
        _arm_graph_storage(out, tier)
        _arm_extraction(out, tier)
        return out
    reg = _make_sdk(namespace="registry")
    rows = reg._get_registry().query(
        "MATCH (t:Team {id:$id}) "
        "RETURN t.tier, t.max_users, t.max_graphs, "
        "t.max_points, t.max_api_keys, t.max_sessions, "
        "t.subscription_status, t.grace_until",
        params={"id": org_id},
    ).result_set
    if not rows:
        raise OrgNotFoundError(f"Team {org_id!r} not found in registry")
    tier, mu, mg, mp, mak, _ms, sub_status, grace_until = rows[0]
    base_tier = tier or "free"
    from tortoise.billing import effective_tier
    tier = effective_tier({"tier": base_tier,
                           "subscription_status": sub_status,
                           "grace_until": grace_until})
    from tortoise.pricing import tier_limits
    lim = tier_limits(tier)
    if tier != base_tier:
        # #8893: lazy grace degrade — replace the paid-tier stored caps with
        # the degraded tier's caps (None here means UNLIMITED in the registry
        # contract, so an explicit free-tier value is required — never None).
        mu = lim["max_users_per_team"]
        mg = lim["max_graphs_per_team"]
        mp = lim["max_graph_nodes"]
        mak = lim["max_api_keys"]
    out = {
        "org_id": org_id,
        "tier": tier,
        # max_users/max_graphs: None means unlimited (Team tier); preserve it.
        "max_users": coerce_limit(mu, "max_users", default=None,
                                   org_id=org_id),
        "max_graphs": coerce_limit(mg, "max_graphs", default=None,
                                    org_id=org_id),
        "max_points": coerce_limit(mp, "max_points",
                                    default=lim["max_graph_nodes"], org_id=org_id),
        "max_api_keys": resolve_max_api_keys(
            mak, tier=tier, default=lim["max_api_keys"], org_id=org_id),
        # #4010: sessions are unlimited for every tier — the flat 1000 was
        # an inherited code fallback, never a ratified cap (see the module
        # comment above). `_ms` (the stored t.max_sessions) is read so the
        # removal is VISIBLE at the exact site that could re-introduce the
        # cap — and then NOT honoured, because a stored 1000 must never
        # re-cap an org (the trap this issue names). Clearing the stored rows
        # is the defence-in-depth half; ignoring them here is the half that
        # actually decides.
        "max_sessions": None,
    }
    _arm_graph_storage(out, tier)
    _arm_extraction(out, tier)
    return out


def api_key_occupies_slot(org_id: str, key_id: str, sdk=None) -> bool:
    """#4355: True iff `key_id` is a row that ``_count_resource(org_id,
    'api_keys')`` counts RIGHT NOW — i.e. it currently occupies exactly one
    ``max_api_keys`` slot.

    This is NOT a fourth count. It is the api_keys cap predicate applied to
    ONE id, and it exists for exactly one caller: the replacement-aware rotate
    primitive, which may credit the slot it is about to release only when the
    displaced row is one the cap actually charged. Without this proof a
    revoked / expired / bootstrap row id would buy a free slot (the count
    never held it) and rotate would become a cap hole.

    The two lanes read through the SAME sources ``_count_resource`` uses —
    Supabase: ``active_api_keys`` (the shared live-set reader) minus the
    ``created_via='bootstrap'`` exclusion; registry: the same WHERE clause the
    registry count carries — so the two can never disagree about what is LIVE
    or about what is cap-exempt. ``tests/test_quota.py`` pins the parity
    (the count equals the number of rows this predicate accepts).
    """
    if not org_id or not key_id:
        return False
    from tortoise.supabase_control import (  # noqa: I001
        active_api_keys, get_control_plane, is_supabase_enabled,
    )
    if is_supabase_enabled():
        cp = get_control_plane()
        return any(
            r.get("id") == key_id and r.get("created_via") != "bootstrap"
            for r in active_api_keys(cp, org_id)
        )
    reg = (sdk if sdk is not None and getattr(sdk, "_namespace", None) == "registry"
           else _make_sdk(namespace="registry"))
    rows = reg._get_registry().query(
        "MATCH (k:APIKey {org_id: $tid, id: $kid}) "
        "WHERE k.revoked_at IS NULL "
        "AND (k.created_via IS NULL OR k.created_via <> 'bootstrap') "
        "AND (k.expires_at IS NULL OR k.expires_at > $now) RETURN k.id",
        params={"tid": org_id, "kid": key_id,
                "now": datetime.now(UTC).isoformat()},
    ).result_set
    return bool(rows)


#: #5140: THE definition of "this `:Source` is a metered document" — the
#: `documents` resource's predicate (#1726 slice 1, re-pointed by D10).
#: `count_org_usage` counts with it, and the WRITE-side guards that refuse a
#: caller demotion out of this class test with :func:`is_metered_document_kind`: the two `:Source`
#: surfaces (`sdk._refuse_document_kind_demotion`) read the stored genre through
#: :func:`stored_source_document_kinds`, and the document writers
#: (`EventAPI.add_document`, `sdk._doc_write`) through
#: :func:`refuse_document_writer_demotion`. They are halves of one rule and must
#: be edited together — the escape in #5140 existed because the predicate had a
#: single consumer (the counter) and no defender.
DOCUMENT_METER_PREDICATE = (
    "s.documentKind IS NOT NULL AND s.documentKind <> 'transcript'"
)


def is_metered_document_kind(kind: str | None) -> bool:
    """Python half of :data:`DOCUMENT_METER_PREDICATE`.

    A `:Source` counts against the `documents` cap iff its `documentKind` is
    non-NULL and is not the `transcript` genre. ``None`` is NOT a document
    (no COALESCE-to-empty: that would meter every session/connector/provenance
    Source — the #1726 price change D10 forbids).
    """
    return kind is not None and kind != "transcript"


#: The ONE genre :data:`DOCUMENT_METER_PREDICATE` exempts. Named because the
#: WRITE side needs it too: it is the only value that moves a node out of the
#: metered class, so every defender gates on it rather than on a literal.
DOCUMENT_KIND_TRANSCRIPT = "transcript"


def stored_source_document_kinds(g, id_val: str):
    """The `documentKind`s the `:Source` nodes a write for ``id_val`` would hit.

    #5140: the meter's KEY has to be readable at every door that writes it,
    and read with the SAME key discipline as the write — the primary identity
    prop then the declared secondary (`_source_reachable_by`'s rule, #5196) —
    or a url-only STUB hides its stored genre from the guard while staying
    writable. That discipline lives in `tortoise.projection` (the writers' own
    declaration), so it is imported FUNCTION-LEVEL: `quota` stays a leaf
    module (stdlib-only at import time) and every door — `sdk.create_source`,
    `sdk._doc_write`, `EventAPI.add_document` — reads the genre the same way.

    Returns the LIST of stored kinds, because the write this guards is
    ``MATCH (n:Source {key:$id}) SET n += $p`` — it applies to EVERY node the
    key matches, not to one. An earlier revision returned ``rows[0][0]`` (the
    first row of the first matching key) and the guard therefore answered about
    a node the write might not be the relevant one: with two `:Source` nodes
    sharing the key and the non-metered one sorting first, the guard read
    ``None``, admitted the write, and the `SET` demoted the metered sibling out
    of the cap (#5140 review cycle 4 — reproduced, meter 1 -> 0). Reading ALL
    rows and refusing if ANY is metered makes the guard fail closed on the whole
    reachable set; the empty list means "no such `:Source` — nothing stored".
    """
    from tortoise.projection import _ENTITY_ID_PROP, secondary_entity_id_props

    keys = (_ENTITY_ID_PROP.get("Source", "id"),
            *secondary_entity_id_props("Source"))
    kinds: list = []
    for key in keys:
        rows = g.query(
            f"MATCH (n:Source {{{key}:$id}}) RETURN n.documentKind",
            params={"id": id_val},
        ).result_set
        # ⛔ NO early return: keep reading every key's rows (see the docstring).
        kinds.extend(r[0] for r in rows)
    return kinds


def refuse_document_writer_demotion(g, doc_id: str, document_kind,
                                    *, surface: str) -> None:
    """#5140 P1 (review cycle 3): the DOCUMENT writers refuse a demotion LOUDLY.

    THE RULE. `documentKind` is the meter key (`DOCUMENT_METER_PREDICATE`), so
    the two `DocumentCreated` producers that take the genre from a TENANT —
    `EventAPI.add_document(document_kind=...)` and
    `sdk._doc_write(frontmatter type=..., <doc id>)` (the `/v1/index/docs`
    re-index path) — may not move an already-metered document out of the
    counted class. Both merge a caller-chosen/derived `:Source` url, so both
    could demote a document one call at a time (MEASURED, 3 seeded documents:
    meter 3 -> 2 -> 1) and free a `documents` slot per call.

    WHY IT IS HERE AND NOT ONLY IN THE FOLD. The fold
    (`entities.py::_upsert_document`) DROPS such a demotion inside its own
    CASE clause, because that same statement is the journal REPLAY fold and a
    rebuild must stay total — a raise there would abort `rebuild_all` on a log
    that already holds a pre-guard record. Producers are NOT replay, so they
    raise: a silent no-op would leave the caller believing it wrote (the
    `raw_state`/`rawState` precedent `sdk._refuse_document_kind_demotion`
    cites), and `/v1/index/docs` would report a document as re-indexed while
    the graph kept its previous genre.

    THE GATE IS THE VALUE, not a query: `transcript` is the only genre the
    predicate exempts, so almost every document write returns here without
    touching the graph (the index path writes one document per file).

    NOT refused, deliberately: SETTING a genre where none is stored (that is
    how a document is minted — the caller-controlled `transcript` MINT is the
    remaining door recorded on #5140, where the genre vocabulary is the
    product decision), a metered -> metered retarget (`report` -> `brief`,
    both counted), and a write that repeats the genre already stored.
    """
    if document_kind != DOCUMENT_KIND_TRANSCRIPT:
        return
    stored_kinds = stored_source_document_kinds(g, doc_id)
    metered = [k for k in stored_kinds if is_metered_document_kind(k)]
    if not metered:
        return
    raise ValueError(
        f"`document_kind='transcript'` would move the document {doc_id!r} out "
        f"of the metered `documents` set (stored documentKind={metered[0]!r}; "
        f"the `documents` cap counts `{DOCUMENT_METER_PREDICATE}`). The genre "
        f"of an existing document is not caller-writable in the demotion "
        f"direction through `{surface}` (#5140 — metering a node a caller can "
        f"un-meter is not a cap). Delete the document and re-ingest it if it "
        f"really is a transcript; to record that a source became unavailable, "
        f"use `register_source(..., raw_state=...)`."
    )


def count_org_usage(org_id: str, resource: str, sdk=None) -> int:
    """Count current usage for a resource. Raises QuotaCheckError on failure.

    Public so callers needing the raw count (e.g. extraction-aware estimates)
    can use it without duplicating the fail-closed handling.

    Supported resources: points, api_keys, sessions, users, graphs,
    documents (#1726: the document-bearing :Source count with the transcript
    discriminator — D10, ONTOLOGY v3.15 §4.4).
    ``points`` counts non-episodic Points + Object/Subject nodes (#1911) +
    non-episodic Event nodes (#1977).
    """
    return _count_resource(org_id, resource, sdk=sdk)


# ── #16804: single-flight coalescing for the legacy `points` count ─────────
#
# The legacy `points` dimension is a full-graph node count
# (`MATCH (n) WHERE (n:Point ...) OR n:Object OR n:Subject OR (n:Event ...)
# RETURN count(n)`). On the hosted production graph (29k+ nodes, single-threaded
# FalkorDB) that scan costs ~2.6-3.0 s per gate call — measured live as
# `write_stages.quota.last_ms: 2628.55` on a single `create_entity`, and five
# concurrent `tortoise_link_entities` calls serialized five scans past the 10s
# MCP wait bound (#16742). Coalescing CONCURRENT reads of the SAME graph onto
# ONE in-flight scan preserves exact pre-write enforcement for sequential
# writes (no TTL cache: the next write after a settled scan re-counts) while a
# burst pays one authoritative snapshot instead of N.
class _PointCountFlight:
    __slots__ = ("error", "event", "value")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.value: int | None = None
        self.error: BaseException | None = None


_POINT_COUNT_FLIGHTS: dict[tuple[str, str], _PointCountFlight] = {}
_POINT_COUNT_FLIGHTS_LOCK = threading.Lock()


def _point_count_flight_key(org_id: str, sdk) -> tuple[str, str]:
    graph = (
        getattr(sdk, "_graph_name", None)
        or getattr(sdk, "_namespace", None)
        or ""
    )
    return (str(org_id), str(graph))


def _count_points_single_flight(org_id: str, sdk) -> int:
    """Run one authoritative point count, coalescing concurrent callers (#16804)."""
    key = _point_count_flight_key(org_id, sdk)
    with _POINT_COUNT_FLIGHTS_LOCK:
        flight = _POINT_COUNT_FLIGHTS.get(key)
        leader = flight is None
        if leader:
            flight = _PointCountFlight()
            _POINT_COUNT_FLIGHTS[key] = flight
    assert flight is not None
    if not leader:
        flight.event.wait()
        if flight.error is not None:
            raise flight.error
        return int(flight.value or 0)
    try:
        rows = sdk._get_proj().g.query(
            "MATCH (n) "
            "WHERE (n:Point AND (n.is_episodic IS NULL OR n.is_episodic = false)) "
            "   OR n:Object OR n:Subject "
            "   OR (n:Event AND (n.is_episodic IS NULL OR n.is_episodic = false)) "
            "RETURN count(n)",
        ).result_set
        value = int(rows[0][0])
        flight.value = value
        return value
    except BaseException as exc:
        flight.error = exc
        raise
    finally:
        with _POINT_COUNT_FLIGHTS_LOCK:
            if _POINT_COUNT_FLIGHTS.get(key) is flight:
                _POINT_COUNT_FLIGHTS.pop(key, None)
        flight.event.set()


def _count_resource(org_id: str, resource: str, sdk=None) -> int:
    """Count current usage for a resource. Raises QuotaCheckError on failure.

    Supported resources:
    - points: non-episodic Points in tenant graph (the Point-level
      ``is_episodic`` flag is the quota discriminator — #947, epic #909
      §4.4; legacy Points without the flag count as non-episodic,
      fail-closed, until graph-scripts/backfill_is_episodic.py backfills
      them, R-18) PLUS all Object/Subject nodes (#1911 — the /v1/objects
      + /v1/subjects gates check this resource, and Object/Subject carry
      only their own labels, so they must be counted here or the cap is
      vacuous for those writes) PLUS non-episodic Event nodes (#1977 — the
      SAME vacuity on `tortoise_create_event`; the SAME fail-closed flag rule,
      so capture-minted Events stamped ``is_episodic: true`` stay excluded)
    - api_keys: LIVE (non-revoked, non-expired) API keys that COUNT against
      max_api_keys. A bootstrap (24h session) credential is cap-EXEMPT
      (R13/#4140) and excluded; a NULL/legacy ``created_via`` is a DURABLE
      row and COUNTS (fail-closed). In registry (Cypher) and Supabase.
    - sessions: Session nodes in tenant graph (MATCH (s:Session) — NOT the
      all-nodes count; #947 P0)
    - users: active Membership nodes in registry
    - graphs: Graph nodes in registry
    - documents (#1726): document-bearing :Source nodes in the tenant graph
      with the discriminator ``documentKind IS NOT NULL AND documentKind
      != 'transcript'``. D10 (ONTOLOGY v3.15 §4.4): a document is a :Source,
      so the cap is RE-POINTED at :Source — never retired (that would ungate
      /v1/index/docs) and never folded into the node cap (that would silently
      meter ~2,193 non-document sources). A NULL documentKind is NOT a
      document (no COALESCE-to-empty: that would meter every session/connector/
      provenance Source, the exact #1726 price change D10 forbids); session
      transcripts (documentKind='transcript', the /v1/sessions commit MERGE at
      hosted_api.py) are EXCLUDED so a captured session never consumes the docs
      gate.
    """
    try:
        # ── Registry-scoped counts (api_keys, users, graphs) ──
        # The membership test is the SAME declaration `TENANT_GRAPH_RESOURCES`
        # derives from, so the branch and every gate that mirrors it cannot
        # disagree (#4051).
        if resource in REGISTRY_SCOPED_RESOURCES:
            # #765 (plan Task 8 quota paths): in Supabase control-plane mode
            # the count reads Supabase via the seam — post-flip the registry
            # is DELETED, so a registry count would fail-open (0 nodes) or
            # 500. Mirrors the registry predicates exactly:
            #   api_keys: revoked_at IS NULL AND not expired (#2426/#2481)
            #             AND not created_via='bootstrap' (#4140/R13 —
            #             a REVOKED row is an audit tombstone (retained for
            #             audit + swept later, #685) that must NEVER consume
            #             the plan's max_api_keys budget; an expired-but-
            #             unrevoked key must never wedge an org at its cap;
            #             the auth layer already refuses both, so counting
            #             them would hold a slot for a dead credential.
            #             Pre-#2426 durable keys never carried expiry. The
            #             expiry filter (expires_at IS NULL OR > now) mirrors
            #             the bootstrap cap queries' own predicate.
            #             #4140 (R13): a bootstrap (24h session) key is
            #             cap-EXEMPT — this count was the ONE outlier that
            #             omitted the exclusion every recovery-mint lane
            #             already carries (hosted_api.session_key both lanes,
            #             sdk._signup_token_recover, recover_team_key), so a
            #             session credential silently burned a paid durable
            #             slot. The exclusion is NULL-TOLERANT: a NULL/legacy
            #             created_via is a DURABLE row and COUNTS
            #             (fail-closed). #2481 audit: this predicate is the
            #             ONE count shared by the standalone max_api_keys
            #             mint gates (hosted_api._mint_key for POST
            #             /v1/team/keys + per-graph key mints, REST
            #             _check_org_limit / enforce_org_limit — MCP carries
            #             no api_keys gate).),
            #   users:    status IS NULL OR status = 'active'
            #   graphs:   the default graph derived from organizations.graph_name
            #             PLUS custom graph rows from the ``graphs`` table
            #             (20260901000001, C1 #2110) — custom ACTIVE graphs
            #             count toward max_graphs; deleted rows excluded.
            #             Pre-C1 schema (no graphs table) degrades to
            #             default-only via the graph_metadata drift path.
            #             NOTE: this means the EXISTING create_graph limit
            #             gate now counts custom graphs in Supabase mode —
            #             enforcement semantics shift the moment C2's
            #             provisioning INSERT lands (review P2, recorded).
            # Selfhost (registry mode) keeps the registry count.
            from tortoise.supabase_control import (  # noqa: I001
                active_api_keys, get_control_plane, graph_metadata,
                is_supabase_enabled,
            )
            if is_supabase_enabled():
                cp = get_control_plane()
                if resource == "api_keys":
                    # #4140 (R13): bootstrap (24h session) rows are
                    # cap-EXEMPT — the SAME predicate the recovery-mint lane
                    # applies (hosted_api._session_key_supabase). Liveness
                    # (non-revoked + non-expired) comes from the shared
                    # active_api_keys() reader, so this count and the
                    # recovery lane can never disagree on what is LIVE.
                    # The bootstrap exclusion is applied in PYTHON, never as
                    # a PostgREST `created_via=neq.bootstrap` filter: SQL
                    # `<>` drops NULL rows, and a legacy row with a NULL
                    # created_via is DURABLE and must still count
                    # (fail-closed — #4140 adversarial T4).
                    return len([r for r in active_api_keys(cp, org_id)
                                if r.get("created_via") != "bootstrap"])
                if resource == "users":
                    rows = cp.query(
                        "org_memberships", select=["status"],
                        filters=[("org_id", "eq", org_id)],
                    )
                    return len([r for r in rows
                                if r.get("status") in (None, "active")])
                # graphs: default graph exists whenever the org row does
                return len(graph_metadata(cp, org_id))
            reg = (sdk if sdk is not None and getattr(sdk, "_namespace", None) == "registry"
                   else _make_sdk(namespace="registry"))
            if resource == "api_keys":
                # #2426: expiry filter mirrors the supabase lane — expired
                # durable keys never count against max_api_keys.
                # #4140 (R13): bootstrap (24h session) rows are cap-EXEMPT
                # — the SAME predicate the recovery-mint lane uses
                # (hosted_api.session_key, registry lane). NULL created_via
                # (legacy selfhost) COUNTS: Cypher `NULL <> 'bootstrap'` is
                # NULL, so the explicit IS NULL arm is required (this is the
                # over-exemption direction the cap must fail closed on).
                rows = reg._get_registry().query(
                    "MATCH (k:APIKey {org_id: $tid}) WHERE k.revoked_at IS NULL "
                    "AND (k.created_via IS NULL OR k.created_via <> 'bootstrap') "
                    "AND (k.expires_at IS NULL OR k.expires_at > $now) RETURN count(k)",
                    params={"tid": org_id, "now": datetime.now(UTC).isoformat()},
                ).result_set
            elif resource == "users":
                rows = reg._get_registry().query(
                    "MATCH (m:Membership {org_id: $tid}) "
                    "WHERE m.status IS NULL OR m.status = 'active' RETURN count(m)",
                    params={"tid": org_id},
                ).result_set
            else:  # graphs
                rows = reg._get_registry().query(
                    "MATCH (g:Graph {org_id: $tid}) "
                    "WHERE g.status IS NULL OR g.status <> 'deleted' "
                    "RETURN count(g)",
                    params={"tid": org_id},
                ).result_set
            return int(rows[0][0])

        # ── Tenant-graph-scoped counts (sessions, points) ──
        if sdk is None:
            # #8906: this fallback is the DEFAULT graph `org_{org_id}`, NOT the
            # request's — a custom-graph-bound key writes elsewhere. So a caller
            # reaching here for a tenant-graph resource with a RESOLVED request
            # SDK absent is counting a graph the request MAY NOT WRITE — for a
            # graph-bound key, and for a promoted default; for the bound-DEFAULT
            # and org-wide classes whose default IS ``org_{org_id}`` the graph
            # coincides, and the cost there is a SECOND HANDLE, not a wrong
            # count. See `enforce_org_limit`'s `sdk:`/`sdk_factory:` docs for the
            # full contract. ⚠️ The ONE deliberate exception is
            # `hosted_api._gate_sdk_for`'s unresolved-binding arm, which answers
            # `None` ON PURPOSE (no write can occur — `_data_sdk` refuses 403 —
            # so substituting a graph here WOULD be a fail-open widening); it
            # reaches this line by design and is not the defect this comment
            # describes.
            sdk = _make_sdk(namespace=org_id)
        if resource == "documents":
            # #1726 Slice 1, re-pointed by D10 (ONTOLOGY v3.15 §4.4): the
            # documents resource counts document-bearing :Source nodes with
            # the transcript discriminator (T2-P2a). Only a non-NULL
            # documentKind is a document — a session/connector/provenance
            # Source has no documentKind and must NOT be metered (that is the
            # #1726 price change D10 forbids). Session transcripts
            # (documentKind='transcript', hosted_api.py commit MERGE) are
            # excluded so capture never consumes the docs gate (the gate fires
            # on /v1/index/docs ONLY).
            rows = sdk._get_proj().g.query(
                "MATCH (s:Source) "
                f"WHERE {DOCUMENT_METER_PREDICATE} "
                "RETURN count(s)",
            ).result_set
            return int(rows[0][0])
        if resource == "sessions":
            # #947 (epic #909 §4.4, W-4): the P0 — count Session nodes, NOT
            # all nodes. Pre-fix this fell through to MATCH (n) (~25 nodes
            # per captured session) → false 402 after ~40 captures.
            rows = sdk._get_proj().g.query(
                "MATCH (s:Session) RETURN count(s)",
            ).result_set
            return int(rows[0][0])
        # points: non-episodic Points PLUS Object/Subject nodes (#1911). The
        # Point-level is_episodic flag is the Point discriminator — a MISSING
        # flag counts as non-episodic (fail-closed, R-18): legacy regex-path
        # captures lack it and must be backfilled episodic by
        # graph-scripts/backfill_is_episodic.py, else false 402s persist for
        # existing capture users. Object/Subject nodes are counted
        # UNCONDITIONALLY: they carry only their own labels (projection/
        # entities.py _upsert_object/_upsert_subject) and previously NEVER
        # appeared in this count — the /v1/objects + /v1/subjects gates
        # (hosted_api._check_org_limit resource="points") and the MCP
        # create_object/create_subject tools (_quota_gated "points") checked
        # a count that could only ever see Points, so a free org could write
        # unbounded objects/subjects without ever 402ing (bug-hunt 2026-08-28
        # server P2-1, #1911). max_points IS the pricing max_graph_nodes node
        # cap (tortoise.pricing tier_limits) — counting Object+Subject
        # against it applies the plan's real node cap, not a Point-only cap.
        # #1844 interplay (recorded intent): the GitHub indexer is an
        # UNGATED object writer (its write path in `hosted_api.py` — no
        # points-quota preflight, by design). Its minted Object nodes now count against
        # the cap, so an indexing-heavy org can be pushed past max_points,
        # after which all points-gated writes 402 until upgrade — the
        # intended "0 uncapped object/subject growth" posture. A future
        # indexer preflight (follow-up) would gate the job itself.
        #
        # #1977 (code-review gate on PR #1974): the SAME vacuity recurred on the
        # Event label — `tortoise_create_event` is `_quota_gated("points")`
        # (mcp_server.py), but a DIRECT call defaults to `is_episodic=None` and
        # mints a flag-less Event this query never saw, so a free org could mint
        # unbounded Events without ever 402ing (the gate was decoration — its
        # failure mode was indistinguishable from its success mode). Events are
        # graph NODES and ``max_points`` IS the pricing ``max_graph_nodes`` cap
        # (the recorded GAP-B / MAIN-DELTA 2 decision,
        # docs/plans/2026-08-08-310-stripe-billing.md — "the points counter
        # counts graph nodes"), and #1911 resolved the identical finding for
        # Object/Subject by ADDING the missing label rather than dropping the
        # gate — dropping it here would re-open the unbounded-growth hole for
        # one more writer. So the Event branch carries the SAME fail-closed
        # R-18 predicate as Point: a MISSING flag counts as non-episodic.
        #
        # Events reaching this branch carry ``is_episodic`` UNSET, which is
        # why they ARE charged. THREE writers stamp it true: the SDK capture
        # door (the public ``capture_session`` was retired by #4282 and its body
        # survives as the private ``_capture_session``, which still passes
        # ``is_episodic=True`` to ``create_event`` — the rename changed the
        # NAME, not the write, so the count does not move with it), the
        # ``sessionCaptured`` Event minted by the hosted capture path, and the
        # hosted commit path, which sets
        # ``e.is_episodic=true`` on its AgentSession Event and on its
        # extracted occurrence Events. Those stay EXCLUDED — that exclusion is
        # what keeps this change from re-charging the capture users the #947
        # backfill exists for. It is NOT a kind allowlist: the discriminator
        # stays the ``is_episodic`` flag, exactly as for Points. Conversely,
        # ``_session_event_write`` (the session index path — its docstring
        # pins "no is_episodic on the index path") and a direct
        # ``create_event`` without the explicit kwarg (``tortoise_create_event``)
        # leave the flag unset and their Events therefore COUNT.
        return _count_points_single_flight(org_id, sdk)
    except QuotaCheckError:
        raise
    except Exception as e:
        from .security import redact_error
        redacted = redact_error(e)
        _logger.error(
            "quota count failed (fail-closed): team=%s resource=%s error=%s",
            org_id, resource, redacted, exc_info=True,
        )
        # ⛔ `redacted` stays in the LOG only, never in the tenant body
        # (#15647). `redact_error` does NOT strip this shape — measured: it
        # returns the text byte-identical, preserving `host=…, port=5432` and
        # the RPC path (same finding as the `_lock_status_block` comment in
        # `hosted_api`). This message is rendered verbatim by
        # `_raise_quota_check_failed`, so the body carries curated text.
        raise QuotaCheckError(
            f"the {resource} usage could not be counted for this team "
            "- refusing rather than reading an unmeasured figure as unlimited"
        ) from e


def _resolve_count_sdk(sdk, sdk_factory, *, org_id, resource):
    """The SDK `_count_resource` must count through, built LAZILY (#4051).

    The gate can return before it ever counts — an explicitly-`None` limit is
    unlimited (#683) and `sessions` is now always that (#4010), and the
    `documents` derived branch returns for an unlimited `max_points`. Resolving
    the graph SDK eagerly therefore built and parked one per gate call for a
    count that never runs: measured by the #4051 reviewer on the capture lane as
    **0 -> 1 `_make_sdk` calls per capture, 764 us of it embedded**, on the event
    loop. A factory defers it to the moment the count is actually taken.

    Errors are re-raised as `QuotaCheckError`, never left as the bare exception
    the construction raised: `_count_resource` used to own this construction and
    turned every failure into that fail-closed class (500 + an ERROR log). A
    caller that passes a factory relies on the same contract, so the factory call
    must not become the one way a counting fault escapes unclassified.

    `org_id`/`resource` exist for the LOG ONLY, and they are not optional: every
    other fail-closed log in this module carries `team=%s resource=%s`
    (`_count_resource`, the unreadable-limit and missing-limit arms), and
    `_check_org_limit`'s #686 paragraph promises exactly that for every
    data-fault `QuotaCheckError`. A construction fault IS one, so an
    unattributable line here would be the one class a team/resource dashboard
    silently drops (#4051 convergence review).
    """
    if sdk is not None or sdk_factory is None:
        return sdk
    try:
        return sdk_factory()
    except QuotaCheckError:
        raise
    except Exception as e:
        from .security import redact_error
        redacted = redact_error(e)
        _logger.error(
            "quota count sdk unavailable (fail-closed): team=%s resource=%s "
            "error=%s", org_id, resource, redacted, exc_info=True)
        # ⛔ The same curated-text rule as `_count_resource` above (#15647):
        # `redact_error` does not strip the transport shape, and this message is
        # rendered by `_raise_quota_check_failed` as `Quota check failed: {e}`.
        # The prefix is load-bearing — `test_4051_gate_graph` keys on it.
        raise QuotaCheckError(
            "quota count sdk unavailable - refusing rather than counting "
            "through a handle that could not be made") from e


#: #15822 — the write-door seams for the ``graph_storage`` dimension: the LIVE
#: per-graph meter, and (ONLY when explicitly ARMED) the make-room hook.
#:
#: The meter is the LIVE measurement of the org's active graphs (60 s process
#: cache) instead of the up-to-24 h durable ledger gauge, because a cap input
#: that does not move when the LIVE graph is evicted cannot be repaired by
#: evicting it (#13989's measured 796 MB against a 102 MB cap).
#:
#: The hook is behind TWO flags (review cycle 12, P3 — this named one):
#: ``TORTOISE_PROJECTION_EVICTION_ARMED`` (default "0") for the eviction itself,
#: AND ``TORTOISE_LIVE_GRAPH_METER`` (default ON) because a pass can only move
#: the figure the gate READS — with the live meter off the gate refuses on the
#: durable ledger, which eviction provably cannot move, so arming there would be
#: a destructive no-op. It also needs the request's own SDK — the store the write
#: lands in — so a door with no handle gets the meter's ledger fallback and NO
#: eviction, which is exactly the pre-#15822 behaviour. Both are lazy imports:
#: this module is imported by the gate's callers before the gate itself in
#: several lanes.
#:
#: ⛔ ``org_quota_state`` MUST NOT use this hook. It is a READ-ONLY report, and
#: an eviction is a mutation: a health probe that deletes nodes on every poll is
#: the shape #15822's precondition D names.
_GRAPH_STORAGE_DIMENSION = "graph_storage"

#: One WARNING per process for a DEPLOYMENT-GLOBAL misconfiguration: eviction is
#: ARMED while the usage signal is OFF. `enforce_org_limit` runs on every gated
#: write of every org, so an unthrottled line here is one ERROR per write
#: fleet-wide — it would drown the signal it exists to give and inflate log
#: volume on the hot path (review cycle 3, P2). The condition is not per-tenant,
#: so a per-org throttle (like `_signal_allowed`) is the wrong instrument.
_USAGE_SIGNAL_WARNING_EMITTED = False


def _graph_storage_write_seams(
        sdk: object, org_id: str | None) -> tuple[dict, object | None]:
    """``(meters, make_room)`` for the write gate (#15822)."""
    from .allowance_gate import make_live_graph_storage_meter

    # ⛔ NO EAGER PROJECTION ATTACH HERE (review cycle 5, P2). The live meter
    # attaches it LAZILY, inside the meter itself, so a gate that refuses this
    # write without consulting the graph-storage dimension never builds a graph
    # handle (`hosted_api`'s measured rule: "a gate that RETURNS before counting
    # must not build a graph handle to prove it"). See
    # `allowance_gate.make_live_graph_storage_meter._meter`.
    meters = {_GRAPH_STORAGE_DIMENSION: make_live_graph_storage_meter(sdk)}
    if sdk is None or not org_id:
        return meters, None
    try:
        from .allowance_gate import meter_is_live
        from .projection_eviction import (
            build_production_make_room,
            eviction_armed,
        )

        # ⛔ A PASS THAT CANNOT MOVE THE FIGURE THE GATE READS IS A DESTRUCTIVE
        # NO-OP (review cycle 11, P2). With `TORTOISE_LIVE_GRAPH_METER=0` the gate
        # refuses on the durable ledger, which eviction provably cannot move: the
        # hook would delete real nodes (measured: 7 of 10, a full live org
        # measurement, one destructive pass per cooldown) and the re-read would
        # still be over the stop. The hook exists to move THE FIGURE THE GATE
        # READS, so it is armed only when that figure is the live one — and the
        # ledger flag alone keeps the pre-#15822 behaviour the pair documents.
        if not eviction_armed() or not meter_is_live():
            return meters, None
        # ⛔ TWO FLAGS, ONE PRECONDITION: the pass's ORDER comes from the
        # sanctioned usage signal, which is recorded only while
        # `TORTOISE_USAGE_SIGNAL` is on. An armed hook over an unrecorded signal
        # refuses every attempt (fail-closed), so say so ONCE, loudly, instead of
        # leaving an operator with a silent no-op.
        try:
            from . import usage_signal

            global _USAGE_SIGNAL_WARNING_EMITTED
            if not usage_signal.enabled() and not _USAGE_SIGNAL_WARNING_EMITTED:
                _USAGE_SIGNAL_WARNING_EMITTED = True
                _logger.warning(
                    "graph-storage eviction is ARMED (%s=1) but %s is OFF, so no "
                    "serve has been recorded and every pass will refuse for want "
                    "of an order — turn on %s first (the plan's burn-in step). "
                    "THIS WARNING IS LOGGED ONCE PER PROCESS.",
                    "TORTOISE_PROJECTION_EVICTION_ARMED",
                    "TORTOISE_USAGE_SIGNAL", "TORTOISE_USAGE_SIGNAL")
        except Exception:
            pass
        return meters, build_production_make_room(sdk, org_id=str(org_id))
    except Exception:
        # ⛔ CONTAINED: an arming fault must not disable the gate. The write is
        # then enforced exactly as it is on an unarmed deployment, and the
        # operator sees why in the log.
        _logger.warning(
            "graph-storage eviction could not be armed — enforcing without a "
            "make-room hook (team=%s)", org_id, exc_info=True)
        return meters, None


def _graph_storage_bg_scheduler(sdk: object, org_id: str | None):
    """The non-blocking background eviction trigger for the write gate (#15576).

    Returns a callable compatible with ``enforce_allowances(
    schedule_bg_eviction=…)``, or ``None`` on an unarmed/ledger deployment (the
    same precondition as the synchronous ``make_room`` hook). Kept separate from
    ``_graph_storage_write_seams`` so that helper's tested ``(meters, hook)``
    2-tuple signature stays intact.
    """
    if sdk is None or not org_id:
        return None
    try:
        from .allowance_gate import meter_is_live
        from .projection_eviction import (
            eviction_armed,
            schedule_background_eviction,
        )

        if not eviction_armed() or not meter_is_live():
            return None
    except Exception:
        _logger.warning(
            "graph-storage background eviction could not be armed (team=%s)",
            org_id, exc_info=True)
        return None

    def _schedule(dim, org, allowance, refuse_at, used) -> bool:
        try:
            return schedule_background_eviction(
                sdk, org_id=str(org), allowance_mb=float(allowance),
                stop_mb=float(refuse_at), used_mb=float(used),
                dimension=dim)
        except Exception:
            _logger.warning(
                "graph-storage background eviction scheduling failed "
                "(team=%s)", org, exc_info=True)
            return False

    return _schedule


def _enforce_ruled_allowances(limits: dict, resource: str, org_id: str, *,
                              sdk=None, truth_carried: bool = False):
    """The ruled-dimension ALLOWANCE half of ``enforce_org_limit``.

    ONE seam, two doors: ``enforce_org_limit`` runs it for the node-counted
    resources, and :func:`enforce_capture_limits` (#10133) runs it for the
    CAPTURE door's ``sessions`` allowance dimensions (``graph_storage`` +
    ``capture_extraction``). Keeping it a helper is what makes the capture gate
    the SAME enforcement on the SAME substrate seams — a second copy of the
    import guard / meter plumbing is how one door's allowance drifts off the
    other's.

    ── #5331/#9567 D11-D12: the DIMENSIONS THE OWNER RULED ──────────
    The gate below counts NODES and enforces ``max_points``. The ruled storage/
    LLM dimensions are BYTES (Postgres, graph MB) and TOKENS (extraction), and
    a node count is explicitly NOT the model (#4495/#5331). So they are
    enforced HERE, ahead of the legacy node count, through the ONE declared
    registry (``cost_dimensions``) — see ``tortoise/allowance_gate.py``.

    ⛔ ONE DIMENSION IS ARMED — since #13084 this call is NOT a dict-miss for
    everything. ``resolve_org_limits`` emits ``max_graph_storage_mb`` for every
    PAID tier (solo 77 / pro 102 / team 615 decimal MB, from
    ``pricing.storage_limits``), so ``enforce_allowances`` below compares the
    tenant's measured graph residency against it on the ``points`` and
    ``documents`` doors and raises ``QuotaExceededError`` past the 1.5x hard
    stop (115.5 / 153 / 922.5 MB measured). That is the answer to "what can
    refuse a write": the graph cap can, and this is the call it refuses from.
    ``free``/``anon`` carry ``0`` and are UNARMED (an unset amount is not a cap
    of zero), and ``postgres_storage`` is BLOCKED. Extraction is checked
    separately on the hosted capture path before the points estimate. The ordering the storage
    architecture requires (wire the meter, then configure) is what #13084
    completed for the graph dimension.
    """
    try:
        from .allowance_gate import enforce_allowances
    except Exception as e:
        # A swallowed import here would emit an unmapped 500 this gate promises
        # never to produce (#4051). The gate's own drift check is deliberately
        # LOUD at import (a renamed dimension is a hard failure), so the
        # loudness is preserved inside the documented refusal type instead of
        # escaping as a KeyError/ImportError.
        _logger.error(
            "allowance gate unavailable (fail-closed): team=%s error=%r",
            org_id, e, exc_info=True)
        raise QuotaCheckError(
            # ⛔ NEVER interpolate the import fault (#15356): this text reaches the
            # tenant body via `_raise_quota_check_failed`'s
            # `detail=f"Quota check failed: {error}"`, and an import-time
            # `OSError`/`SyntaxError` carries an absolute server path in its message.
            # The curated remedy stays; the cause is already logged at ERROR above.
            "the allowance gate is unavailable - refusing rather than "
            "checking a limit whose guard cannot be imported") from e
    # #13134: the gate RETURNS the cache-fold verdict it published (and still
    # sets the ContextVar for a fold in this context). Carrying it back is what
    # lets a door whose fold runs in ANOTHER context honour the verdict — see
    # `_check_org_limit_off_loop` in hosted_api, whose capture door hands it to
    # the write lane as data (`cache_fold_denial=`) rather than re-publishing it
    # into the request context (the #13829 lifetime rule).
    _meters, _make_room = _graph_storage_write_seams(sdk, org_id)
    _schedule_bg = _graph_storage_bg_scheduler(sdk, org_id)
    return enforce_allowances(limits, org_id=org_id, resource=resource,
                              truth_carried=truth_carried,
                              meters=_meters, make_room=_make_room,
                              schedule_bg_eviction=_schedule_bg)


def _validated_limit(limits: dict, resource: str, org_id: str) -> int | None:
    """Validate + coerce ONE resource's limit key (fail-closed, #310/#4051).

    Returns the coerced int, or ``None`` when the limit is PRESENT and null
    (explicitly unlimited). Raises ``QuotaCheckError`` when the key is MISSING
    or its value cannot be read as a number — the two fail-closed states that
    must never collapse into "unlimited".

    Shared by ``enforce_org_limit``'s generic path and
    :func:`enforce_capture_limits` (#10133), whose limit check is the
    presence/readability validation of ``max_points`` alone (no count — the
    capture lane's points cap is the estimate-aware gate in
    ``hosted_api._capture_session_impl``).
    """
    limit_key = _RESOURCE_LIMIT_KEYS.get(resource)
    if limit_key is None:
        raise QuotaCheckError(f"unknown quota resource: {resource!r}")
    limit = limits.get(limit_key)
    if limit is None:
        # An explicitly-None limit means UNLIMITED (Team tier: users/graphs
        # stored null) — skip enforcement (#683). Distinguish from a MISSING
        # key, which is fail-closed (#310 GAP-B): never silently fall back to
        # lenient caps.
        # #4010: sessions is no longer the exception to that rule. The flat
        # 1000 it fell back to was an inherited code fallback, never a
        # ratified cap (see the module comment above), so it has no constant
        # to fall back to and its resolved value is always the explicit None
        # — the lenient `if resource == "sessions": limit =
        # DEFAULT_MAX_SESSIONS` branch is deleted, not relocated.
        if limit_key in limits:
            return None
        # ERROR level, for the reason the unreadable-limit refusal below states:
        # `_check_org_limit`'s docstring promises a data-fault refusal is logged
        # with org_id and resource, and this one raised SILENTLY, so that caller
        # demoted the whole class to DEBUG and the fault was ops-invisible. It
        # matters more since #4051 removed the commit lane's `max_sessions`
        # proxy: this is now the commit lane's ONLY presence gate, and a limits
        # dict built without the key refuses every write (a real path —
        # docs/plans/2026-09-11-2977-object-retraction.md records a live
        # "quota check failed: team limits missing max_points" 500 from a stub
        # team).
        _logger.error(
            "quota limit missing (fail-closed): team=%s resource=%s field=%s",
            org_id, resource, limit_key)
        raise QuotaCheckError(f"team limits missing {limit_key} for resource {resource!r}")
    # #4051: the limit is read from the org's OWN source (the resolved
    # `<limit_key>` value) — and a value that cannot be READ as a number is
    # refused, never treated as unlimited. Before this, a non-numeric limit
    # reached the comparison below and raised a bare `TypeError` OUT of the
    # gate: refused only by accident, with no message naming the field, and
    # invisible to every caller that handles the documented `QuotaCheckError`.
    # ⚠️ SCOPE — this validates the dict the GATE IS GIVEN. Since #10136 every
    # stored-limit READER (auth resolvers, `_org_limits_from_node`, the
    # reservation writers and the invitation-seat writers) coerces through
    # `quota.coerce_limit`, so an unreadable stored value is refused there, by
    # field name and at ERROR, before any gate sees it — the auth wrappers map
    # that `QuotaCheckError` to a structured refusal. This validation stays as
    # the defense-in-depth contract for a limits dict handed straight to the
    # gate (a test seam or an internal caller); THE LANE INVENTORY LIVES HERE,
    # ONCE — do not restate it at a caller or in a test docstring.
    #   • `invite_to_org` reads NO stored limit at all: its seat gate checks
    #     active + pending invitations against the TIER's hardcoded number
    #     (`pro` = 2) and refuses with a named 402, so it has no unreadable
    #     stored-limit class.
    # OverflowError is the same class as TypeError/ValueError (`int(float('inf'))`).
    try:
        return int(limit)
    except (TypeError, ValueError, OverflowError):
        # ERROR level, like `_count_resource`'s own failure path (#686): this
        # raises BEFORE the count, so it must not rely on that log — and the
        # pre-change crash (a bare TypeError) DID reach `logger.exception` +
        # Sentry, so a silent refusal here would downgrade a money-gate data
        # fault to an ops-invisible 500 (#4051 review round 4).
        _logger.error(
            "quota limit unreadable (fail-closed): team=%s resource=%s "
            "field=%s value=%r", org_id, resource, limit_key, limit)
        raise QuotaCheckError(
            f"team limits {limit_key} unreadable for resource {resource!r} "
            f"({limit!r})") from None


def check_extraction_allowance(
        limits: dict, *, allow_pause: bool = False) -> tuple[str, str | None] | None:
    """Check extraction on the ledger lane before estimating new points.

    Return the reason and renewal date for a store-only receipt. Keep the
    comparison in the dimension gate. Malformed limits still fail closed.
    """
    from .allowance_gate import _extraction_tokens, enforce_allowances
    from .metering import report_extraction_read_fault

    org_id = limits.get("org_id")
    if not org_id or limits.get("max_extraction_tokens") is None:
        return None
    monthly = limits.get("_extraction_is_monthly", limits.get("tier") not in ("free", "anon"))
    try:
        reading = _extraction_tokens(org_id, lifetime=not monthly, check_drops=True)
    except Exception as error:
        report_extraction_read_fault(org_id, error)
        if not allow_pause:
            raise QuotaCheckError("capture_extraction usage could not be measured") from error
        return "meter-unavailable", None
    try:
        enforce_allowances(
            {"max_extraction_tokens": limits["max_extraction_tokens"],
             "tier": limits.get("tier")},
            org_id=org_id, resource="sessions",
            meters={"capture_extraction": lambda _: reading})
    except QuotaExceededError as error:
        if not allow_pause or error.resource != "capture_extraction":
            raise
        return ("monthly" if monthly else "starter", getattr(reading, "period_end", None))
    return None


def enforce_capture_limits(limits: dict | None, *, sdk=None,
                           truth_carried: bool = False):
    """The CAPTURE door's org gate (#10133).

    Two things, and nothing else:

    1. The fail-closed presence/readability check on the limit that actually
       BINDS on this lane, ``max_points`` (#310 GAP-B / #4051). The
       ``max_sessions`` key is deliberately NOT consulted: sessions are
       unlimited for every tier (#4010), so a valid limits dict that omits that
       key (or carries it as ``None``) must be served cleanly.
    2. The ruled-dimension ALLOWANCE gate on the ``sessions`` resource — the
       declared dimensions are ``graph_storage`` (#13134, the fold's door) and
       ``capture_extraction`` — through the SAME helper ``enforce_org_limit``
       uses. Hosted callers already checked extraction on the ledger lane
       if applicable and pass only the remaining limits here.

    It does NOT count nodes and cannot 402 on ``max_points``: the capture lane's
    points cap is the estimate-aware gate in
    ``hosted_api._capture_session_impl`` (``count + est > max_points``), which
    is conditional on ``(not session_existed or retry_failed_capture) and not
    store_only`` — an idempotent replay writes no non-episodic points and must
    stay ungated.

    The presence check runs FIRST so a degraded limits dict is refused with the
    documented ``QuotaCheckError`` before any meter is read: an unreadable
    ``max_points`` must never be hidden behind an allowance reading.

    Returns the allowance gate's ``CacheFoldDenial`` (or ``None``), exactly as
    ``enforce_org_limit`` does.
    """
    if limits is None:
        return None
    org_id = limits.get("org_id")
    if not org_id:
        return None
    # Both literals are declared in `GATEABLE_RESOURCES`; keep the allow-list
    # invariant explicit, mirroring `enforce_org_limit`'s guard.
    if not {"sessions", "points"} <= GATEABLE_RESOURCES:
        raise QuotaCheckError("unknown quota resource: 'sessions'/'points'")
    _validated_limit(limits, "points", org_id)
    return _enforce_ruled_allowances(
        limits, "sessions", org_id, sdk=sdk, truth_carried=truth_carried)


def enforce_org_limit(limits: dict | None, resource: str, sdk=None, *,
                      slot_credit: int = 0, sdk_factory=None,
                      truth_carried: bool = False):
    """Reject a write when the org is at/over its resource limit.

    Args:
        limits: resolved org limits dict (from resolve_org_limits or the
            authenticated caller). None → skip (stdio/operator, no org).
            A key that is PRESENT and None means UNLIMITED (skip); a MISSING
            key is fail-closed (QuotaCheckError) — build the dict from
            _RESOURCE_LIMIT_KEYS (#310 GAP-B / #4010). ⚠️ The one resource that
            does NOT fail closed on a missing key is `documents`: its cap is
            DERIVED from `max_points` by the branch below, which reads it with
            `limits.get` and so cannot tell an absent key from an explicit
            None — both skip. That branch is reached only from
            `resolve_org_limits`, which always emits the key (#4051).
            A value that cannot be READ as a number is fail-closed, names the
            field, and is logged at ERROR (#4051) — a limit nobody can read is
            never a pass. A value that IS readable is COERCED with `int()` and
            then ENFORCED, so only an unreadable one is refused; the three
            shapes differ and the difference is stated here because it is the
            half a future reader would otherwise have to measure (#4051 review
            rounds 5 and 6): an INTEGER-FORMATTED string is honoured
            (`"1000"` → 1000), a float VALUE truncates (`10.9` → 10), and a
            float-FORMATTED string (`"1000.0"`, `"1e3"`) is UNREADABLE -
            `int()` refuses it and it is refused here too.
        resource: "points" | "api_keys" | "sessions" | "users" | "graphs"
            | "documents".
        sdk: the pre-built SDK this request WRITES through — pass it for every
            resource, and it WINS over `sdk_factory` when given (a caller that
            already holds the handle must not build a second one). ⛔ For a
            TENANT-GRAPH resource (`points`, `sessions`, `documents`) never let
            the count land on `_count_resource`'s `namespace=org_id`
            construction: that is the org's DEFAULT graph ``org_{org_id}`` —
            while a CUSTOM-graph-bound key writes its own
            ``graph_namespace`` (``org_{org_id}_{gid}``). Those two graphs differ
            for that credential class by construction, so such a count compares
            the cap against a graph the request never touches: a full default
            graph refuses writes to an EMPTY bound graph (a permanent refusal)
            and a full bound graph is admitted while the default is small (a cap
            hole). This was #8906, live on every REST points door. Pass the
            request's own SDK; where a caller cannot, `sdk_factory` below is
            what keeps the count on the write's graph. The invariant is MCP's
            house rule verbatim ("count on the SAME org SDK the tool writes to …
            so the count and the write can never target different databases"),
            and the omission is silent — nothing fails loudly when a new door
            forgets it, which is why the contract is stated HERE rather than at
            each caller.
            ⚠️ The bound-DEFAULT class is NOT a lane rule — a bound-default key
            agrees with ``org_{org_id}`` only while the org's storage key is
            ``org_{org_id}``. Its namespace IS the org's STORAGE KEY
            (``organizations.graph_name``), which the hosted org-provisioning
            paths (``create_org`` / ``register_user`` / ``agent_signup`` / tenant
            onboarding) set to ``org_{org_id}`` since #1903; the hosted default
            ``graphs`` row COPIES that key rather than constructing it
            (``supabase_control.insert_graph``), so a legacy/pre-guard key bound
            to the default node opens whatever the key holds and agrees with
            ``org_{org_id}`` only while it is ``org_{org_id}``. That is not
            hypothetical in the hosted lane either: a pre-#1903 org whose
            storage key is ``team_{…}`` diverges, and ``hosted_api`` already
            guards that class
            (``_make_sdk(namespace=org_id)`` "would therefore open, and so MINT, a
            different, absent graph"). In the SELFHOST/registry lane
            ``sdk.org_create`` stores ``graph_name = org_{name}`` (#2023 — the
            divergence is called out in ``hosted_api._data_sdk``'s docstring), so
            a bound-default key there diverges from ``org_{org_id}`` exactly as
            a custom binding does.
            Registry resources (``api_keys``/``users``/``graphs``) are
            unaffected BY THE COUNT: they resolve the registry either way — a
            passed registry-named sdk is reused and any other sdk is discarded
            (``_count_resource``'s registry arm), so the number is the same.
        sdk_factory: #4051 — called ONLY if and when the count is actually
            taken, and only when no `sdk` was passed: for callers that must
            count the graph the write will open but must not build an SDK when
            the limit is unlimited (the capture lane's `sessions` gate is vacuous
            by #4010 and counted nothing before this — it must not start
            building a graph handle to prove it). Mutually exclusive with `sdk`:
            a non-None `sdk` wins and the factory is never called.
            ``hosted_api._gate_sdk_for`` is that factory, and it mirrors the
            OPENER's own call forms — a bound key's own binding, a promoted
            default's namespace — so an omitted sdk counts the graph the write
            lands in for every credential that HAS a write graph. Two arms are
            the deliberate exceptions, both recorded in ``_gate_sdk_for``'s
            docstring: the registry-scoped resources and an UNRESOLVED binding
            answer ``None`` (for the latter no write can occur — ``_data_sdk``
            refuses 403 — so substituting a graph would be a fail-open
            widening). The REST doors pass `sdk=` anyway, for identity (one
            handle for the count and the write) rather than because the fallback
            is wrong.
            ⛔ A non-None `sdk` is NOT sufficient — the pre-#10637 call passed
            one (`_org_sdk_for_credential`, a default-graph handle) and still
            counted another graph. Pass the write graph's SDK, or an
            `sdk_factory` returning it. All 4 current executable call sites do
            (`rg -n 'enforce_org_limit[(]' tortoise/` also prints the `def` and
            two prose mentions): `hosted_api._check_org_limit` supplies
            `sdk_factory=lambda: _gate_sdk_for(org, resource)` (`sdk=sdk` too,
            when its caller already holds the handle); `mcp_server` supplies
            `sdk=_get_org_sdk()`; the two `/v1/index/docs` gates supply
            `sdk=org_sdk`, which IS their write target.
        slot_credit: #4355 — how many slots this write RELEASES as part of the
            same operation, so the admission check is evaluated against the
            post-release count. It exists for exactly ONE caller: the
            replacement-aware rotate primitive, which passes 1 after proving
            (``api_key_occupies_slot``) that the displaced row is counted once.
            MUST be 0 everywhere else, and MUST never become reachable from a
            client-supplied value — an unproven credit is a free slot.
        truth_carried: #13829 — the caller's statement that this write reaches
            the RECORD (the journal is its commit point, ``#7951``) before any
            derived store is touched, so an over-cap reading on a dimension that
            declares ``derived_layer`` (``graph_storage``, the FalkorDB hot
            cache) degrades that store instead of refusing the write. Default
            ``False``, which is the safety property: on a door nobody has proven
            reaches the record, the derived store may be the write's only durable
            copy and refusing is the honest behaviour. See
            ``allowance_gate.enforce_allowances`` for the arm-by-arm contract.

    Raises:
        QuotaExceededError: org at/over limit (402-equivalent) — including a
            RULED dimension at/over its configured allowance (#5331: graph MB /
            Postgres bytes / extraction tokens), which is checked FIRST and
            names the dimension in ``resource``.
        QuotaCheckError: counting failed (fail-closed), or a ruled dimension has
            an allowance configured but NO usable reading (never measured, meter
            fault, older than the stated bound, blocked, or an unreadable limit
            value). See ``tortoise/allowance_gate.py``.
    """
    if limits is None:
        return  # stdio/operator — no org context
    org_id = limits.get("org_id")
    if not org_id:
        return
    # ── the declared universe, enforced — allow-list, deny by default. The
    # guard sits ABOVE the derived branches ON PURPOSE: a derived branch that
    # accepts a resource absent from `DERIVED_CAP_RESOURCES` would keep working
    # here while its resource had silently dropped out of
    # `TENANT_GRAPH_RESOURCES`, so the graph it is counted on would be the
    # default one — #4051's defect, invisible to every test. With the guard, an
    # undeclared derived cap is a classified refusal instead. Message is the
    # existing #5425-registered category, unchanged.
    if resource not in GATEABLE_RESOURCES:
        raise QuotaCheckError(f"unknown quota resource: {resource!r}")

    # The legacy ``points`` count below is deliberately RETAINED (it is a real
    # node cap with its own #4051 history); it is a LEGACY dimension whose unit
    # the owner has replaced, and it stays until an allowance is configured.
    #
    # #5331/#9567 D11-D12: the ruled-dimension allowance half (and its import
    # guard / meter seams) lives in `_enforce_ruled_allowances`, shared with the
    # capture door's `enforce_capture_limits` (#10133).
    _cache_denial = _enforce_ruled_allowances(
        limits, resource, org_id, sdk=sdk, truth_carried=truth_carried)
    # ── documents: DERIVED-CONSTANT cap (T2-P2a, #1726) — handled BEFORE the
    # pricing-keyed generic path. Deliberately NOT in _RESOURCE_LIMIT_KEYS: a
    # pricing.json max_documents field would ripple through tier_limits /
    # _REQUIRED_LIMIT_KEYS / every tier's resolved limits (the KeyError
    # surface the plan pins against) — it is declared in
    # `DERIVED_CAP_RESOURCES` instead, which is what lets the allow-list guard
    # above admit it. max_documents = max_points ×
    # _DOCUMENTS_FROM_POINTS_FACTOR; an explicitly-None max_points is
    # UNLIMITED (Team tier) — skip. The documents gate fires on the
    # /v1/index/docs job ONLY (cycle-3 P2: never an unpinned tenant-global
    # surprise).
    if resource == "documents":
        max_points = limits.get("max_points")
        if max_points is None:
            return _cache_denial  # explicitly-None = unlimited
        try:
            max_points = int(max_points)
        except (TypeError, ValueError, OverflowError):
            # OverflowError (#4051 review round 2): a non-finite stored
            # max_points is the SAME unreadable-limit class the generic path
            # below refuses — this branch derives the documents cap from it, so
            # it must not escape as an unmapped 500 either.
            # ERROR level for the same reason as the generic path (#686): a
            # money-gate data fault is not ops-invisible just because it was
            # caught by the derived branch instead — and `_check_org_limit`'s
            # own comment states that `quota` logged this refusal, which was
            # only true of the generic path until now (#4051 review round 3).
            _logger.error(
                "quota limit unreadable (fail-closed): team=%s resource=%s "
                "field=%s value=%r", org_id, "documents", "max_points",
                max_points)
            raise QuotaCheckError(
                f"team limits max_points invalid for documents resource "
                f"({max_points!r})") from None
        limit = max_points * _DOCUMENTS_FROM_POINTS_FACTOR
        count = _count_resource(org_id, "documents",
                                sdk=_resolve_count_sdk(
                                    sdk, sdk_factory, org_id=org_id,
                                    resource="documents"))
        if count >= limit:
            raise limit_refusal(
                f"Team documents limit reached ({limit}). Upgrade your plan "
                f"to increase it.",
                resource="documents", used=count, limit=limit,
                tier=limits.get("tier"),
            )
        return _cache_denial
    limit = _validated_limit(limits, resource, org_id)
    if limit is None:
        # The key is present and null → explicitly unlimited (#683); the
        # allowance verdict above still travels back.
        return _cache_denial
    count = _count_resource(org_id, resource,
                            sdk=_resolve_count_sdk(
                                sdk, sdk_factory, org_id=org_id,
                                resource=resource))
    # #4614: report what the gate COMPARED (post-credit), never a fresh count —
    # the refusal's numbers must be the ones that produced it.
    used = count - slot_credit
    if used >= limit:
        raise limit_refusal(
            f"Team {resource} limit reached ({limit}). Upgrade your plan "
            f"to increase it.",
            resource=resource, used=used, limit=limit,
            tier=limits.get("tier"),
        )
    return _cache_denial


#: Budget for the ``org_quota_state`` count when a caller wants the boundary
#: report bounded (``health`` does — a monitoring read must never pin a request
#: for as long as a stalled store can stall). Its OWN phase, so it widens no
#: sibling budget; generous relative to ``monitoring.GRAPH_SIZE_TIMEOUT`` (1.5)
#: because this count carries a discriminating predicate over the same graph
#: rather than a label sum, and a report that flaps to ``unknown`` under normal
#: latency is its own false signal.
QUOTA_STATE_TIMEOUT = 3.0

#: Dedicated process-lifetime worker for that count. Deliberately NOT the probe
#: worker nor the graph-size worker: a stalled count on a shared slot would hold
#: it and turn every later ``health`` call into a false ``degraded`` — the #3143
#: symptom class, one phase further out.
QUOTA_STATE_WORKER_NAME = "tortoise-quota-state-worker"


#: Character bound on a reason string that came from somewhere we did not
#: compose (an exception's text, a driver's message).
#:
#: ⛔ IT IS GENEROUS ON PURPOSE (#13526). The old call sites used a bare
#: ``str(exc)[:160]``, and a blind slice does not shorten a sentence, it
#: CORRUPTS it: the allowance gate composes its refusal as ``"… The hard stop
#: is 153 MB measured (1.5x the cap) because this figure is an ESTIMATE whose
#: sampling error is UNMEASURED …"``, and 160 characters lands inside the
#: figure — so ``health.quota.error`` published ``"The hard stop is 15"``, an
#: order of magnitude low and with nothing saying anything had been removed, on
#: the one field the write mandate tells a lane to read before it writes.
#: Measured on the deployed graph, 2026-11-24.
QUOTA_REASON_MAX_CHARS = 2000

#: What a CUT reason ends with. A truncated sentence that does not say so is
#: read as the whole of it, which is how ``"… is 15"`` became a threshold.
QUOTA_REASON_TRUNCATION_MARK = " …[truncated]"


def bounded_reason(text: str,
                    limit: int = QUOTA_REASON_MAX_CHARS) -> str:
    """``text``, cut only if it must be — and SAYING SO when it is (#13526).

    The bound still exists (an exception's text is not ours to trust with a
    health payload's size). What changed is that the bound is wide enough to
    carry the gate's own composed refusals WHOLE, and that exceeding it leaves
    an explicit marker instead of a silent cut in the middle of a number.
    """
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + QUOTA_REASON_TRUNCATION_MARK


def _dimension_unit(name: str | None) -> str | None:
    """The declared unit of ``name``, or ``None`` when it cannot be resolved.

    ⛔ BEST EFFORT, NEVER A RAISE (#13526). A refusal's figures are worth more
    with a unit beside them — a bare ``153`` is the number the brief rules out
    as a diagnosis — but this report must answer even when the registry cannot
    be read, so an unresolvable unit is ``None`` rather than an exception on the
    health path. The unit is TAKEN from the gate's own registry (which takes it
    from ``cost_dimensions``), never restated here: two copies of a unit is how
    a unit factor goes wrong (``allowance_gate`` review round 2).
    """
    if not name:
        return None
    try:
        from .allowance_gate import DIMENSIONS

        for dim in DIMENSIONS:
            if dim.dimension == name:
                return dim.unit
    except Exception:  # noqa: BLE001, RUF100 — a unit is not worth a raise
        _logger.debug("quota state: dimension unit unresolved for %r", name)
    return None


#: The ruled-dimension refusal facts, in their NOT-KNOWN shape.
#:
#: ⛔ PRESENT ON EVERY STATE (#13526), not only on a refusal: a consumer must be
#: able to read ``quota["dimension"]`` without first proving which arm built the
#: block, or the field is one more thing that has to be guessed from prose. On
#: every state except a ruled-dimension refusal they are the honest ``None`` —
#: ``None`` means "no dimension refused this write", never "refused with zero".
_NO_DIMENSION_FACTS: dict[str, object] = {
    "dimension": None,
    "dimension_used": None,
    "dimension_limit": None,
    "dimension_unit": None,
    "dimension_estimated": None,
}


def _dimension_figure(value):
    """Keep an integral figure as ``int`` (the refusal payload's own shape)."""
    try:
        return int(value) if float(value).is_integer() else value
    except (TypeError, ValueError, OverflowError):
        return value


def _with_dimension_breakdown(payload: dict, per_graph_mb) -> dict:
    """Surface the live PER-GRAPH attribution when the meter carried one.

    ``#15822`` plan §3.5: `org_quota_state` surfaces an optional
    ``dimension_breakdown``. ⛔ ATTRIBUTION, NEVER A CAP (`#11758`): the
    ``graph_storage`` allowance stays org-wide, and this sits BESIDE the total so
    a tenant can see which graph holds the bytes — the field's own comment warns
    against reading it as a per-graph limit, and an unconsumed field would invite
    exactly that misreading (review cycle 3, P3).
    """
    if not per_graph_mb:
        return payload
    payload = dict(payload)
    payload["dimension_breakdown"] = {
        "graph_storage": {str(name): float(mb)
                          for name, mb in per_graph_mb.items()}}
    return payload


def quota_state_unavailable(resource: str, reason: str,
                            *, state: str = "unknown") -> dict:
    """The ONE unmeasured shape: every number ``None``, a named reason.

    Module-level so every arm — inside ``org_quota_state``, the bounded runner,
    and ``mcp_server``'s block — builds the SAME shape. ⛔ ``None``, never ``0``
    (#3253 / #9548): an unread counter and a zero are different facts.
    """
    return {"resource": resource, "state": state, "points_used": None,
            "points_limit": None, "points_remaining": None, "error": reason,
            **_NO_DIMENSION_FACTS}


def quota_state_refused(resource: str, reason: str, *,
                        dimension: str | None = None,
                        used: int | float | None = None,
                        limit: int | float | None = None,
                        unit: str | None = None,
                        estimated: bool | None = None) -> dict:
    """The ONE fail-closed-REFUSAL shape: ``closed``, the reason set — plus the
    refused dimension's own figures when the gate carried them (``None`` else).

    Used when the gate refuses before this REPORT could measure the points count
    (a missing/unreadable limit, an allowance seam that refuses or cannot be
    read, a limits resolution that raises). The gate really would refuse in these
    states, so ``closed`` is measured rather than inferred — and ``unknown``
    stays reserved for this report's own inability to finish.

    ⛔ So ``points_*`` is ``None`` here while ``dimension_used`` may be a NUMBER
    (#13526): a ruled-dimension refusal happens AFTER the gate measured that
    dimension and BEFORE any point count, and the two facts are not in
    conflict. The summary line used to say "numbers unknown", which stopped
    being true the moment the dimension's figures were carried.

    ⛔ THE RULED-DIMENSION FACTS ARE CARRIED AS FIELDS, NOT ONLY AS PROSE
    (#13526). ``QuotaExceededError`` already carries ``resource``/``used``/
    ``limit``/``estimated`` — the values the gate COMPARED — because a refusal
    that exists only as prose "is not a distinguishable state" (this module's
    docstring, #4614). This arm used to throw them away and publish a bounded
    slice of the message instead, which on the deployed graph produced a block
    whose only numbers were three ``null``s and whose only threshold was the
    string ``"The hard stop is 15"`` — while the exception it was built from
    held ``graph_storage`` / 329 / 153 / ``True``. ``resource`` stays the
    resource that was ASKED ABOUT (the door), so ``points_*`` keeps its meaning;
    ``dimension*`` names the ruled dimension that actually refused.
    """
    return {"resource": resource, "state": "closed", "points_used": None,
            "points_limit": None, "points_remaining": None, "error": reason,
            "dimension": dimension, "dimension_used": used,
            "dimension_limit": limit, "dimension_unit": unit,
            "dimension_estimated": estimated}


def count_resource_now(org_id: str, resource: str, sdk=None, **_) -> int:
    """``_count_resource`` INLINE — for callers already on the bounded worker.

    ⛔ A nested ``daemon_worker(...).submit`` inside the single-slot worker would
    queue behind the OUTER call that is occupying the only slot, i.e. deadlock
    until the budget expires. So a caller that bounds the WHOLE computation
    (``run_bounded_quota_state``) passes this as ``count_runner``.
    """
    return _count_resource(org_id, resource, sdk=sdk)


def run_bounded_quota_state(compute, resource: str = "points",
                            *, timeout: float | None = None) -> dict:
    """Run a WHOLE quota-state computation on the dedicated worker, bounded.

    Why this exists rather than only bounding the count: resolving/carrying the
    limits is also I/O — ``resolve_org_limits`` opens a registry SDK and runs a
    ``MATCH (:Team)`` query with no timeout in registry mode, and a PostgREST GET
    in Supabase mode. Leaving that on the ``health`` request thread reproduced the
    class ``probe_db``/``_bounded_graph_size`` exist to keep OFF this tool (fresh
    review of #12426: the tool's own new docstring claimed a bounded tail while
    this read was unbounded). ``compute`` must therefore do its own counting
    INLINE (``count_runner=count_resource_now``).

    Never raises: a budget overrun (the worker abandoned, it is a daemon), a
    backlog refusal, or an unexpected failure all return the ``unknown`` shape —
    ``health`` must always answer (#2850).
    """
    from tortoise.monitoring import daemon_worker

    budget = QUOTA_STATE_TIMEOUT if timeout is None else timeout
    try:
        future = daemon_worker(QUOTA_STATE_WORKER_NAME).submit(compute)
    except Exception as exc:  # noqa: BLE001, RUF100 — backlog full must not raise
        return quota_state_unavailable(
            resource, f"the quota-state worker refused the submission "
                      f"({type(exc).__name__}: {bounded_reason(str(exc))})")
    try:
        return future.result(timeout=budget)
    except TimeoutError:
        # The wait can expire AFTER the computation landed (#11962): the future,
        # not the clock, is the only witness that it ran.
        if future.done() and not future.cancelled():
            if future.exception() is None:
                return future.result()
            return quota_state_unavailable(
                resource, f"the quota-state computation failed "
                          f"({type(future.exception()).__name__})")
        return quota_state_unavailable(
            resource, f"the quota-state computation did not finish inside its "
                      f"{budget}s budget")
    except Exception as exc:  # noqa: BLE001, RUF100 — health must always answer
        return quota_state_unavailable(
            resource, f"the quota-state computation failed "
                      f"({type(exc).__name__}: {bounded_reason(str(exc))})")


def _record_first_write_armed() -> bool:
    """Whether this process can serve a ``truth_carried=True`` write (#16385).

    ``TORTOISE_RECORD_DSN`` armed means the write doors that declare
    ``truth_carried=True`` commit the truth to Postgres before touching the
    FalkorDB derived cache; an over-cap ``graph_storage`` reading therefore
    becomes a ``CacheFoldDenial`` (projection lag) instead of a write refusal.
    The DSN is validated through ``record_writer.record_dsn()`` (not merely an
    env-var presence check) so a malformed value is NOT published as a usable
    record-first path: the door that declared truth-carried still fails closed
    when the record refuses the write. Never raises — a report must not turn a
    configuration fault into an exception.
    """
    try:
        from .record_writer import record_dsn
        return record_dsn() is not None
    except Exception:  # noqa: BLE001, RUF100 — malformed/unreadable DSN is NOT armed
        return False


def org_quota_state(limits: dict | None, resource: str = "points", sdk=None,
                    *, timeout: float | None = None, count_runner=None) -> dict:
    """Report the ENFORCED quota boundary WITHOUT raising (#11892 option 3).

    Returns ``{"resource", "state", "points_used", "points_limit",
    "points_remaining", "error", "dimension", "dimension_used",
    "dimension_limit", "dimension_unit", "dimension_estimated"}`` where
    ``state`` is one of:

    - ``"open"`` — a write of this resource would be ADMITTED;
    - ``"closed"`` — ``enforce_org_limit`` would REFUSE it right now. ⛔ This
      includes the gate's **fail-closed** arms, not only a reached cap: a
      missing ``max_points`` key, an unreadable limit, a refused or unreadable
      ruled-dimension allowance, and a count that RAISED are all refusals, so
      every one of them is ``closed``. A report that called those ``open``
      would be the same false PASS (#11153) one layer in;
    - **record-first ``graph_storage`` overflow (#13829 / #16385):** when
      ``TORTOISE_RECORD_DSN`` is armed, the write doors that declare
      ``truth_carried=True`` commit to the Postgres record and degrade the
      FalkorDB derived cache via ``CacheFoldDenial`` rather than raising
      ``QuotaExceededError``. This report asks the gate with
      ``truth_carried=True`` in that case, so a ``graph_storage`` overflow is
      NOT published as ``closed`` / "raises for this write"; the write is
      ADMITTED (``state: "open"``) and the block carries the dimension's
      compared figures plus a ``cache_fold`` block with
      ``state: "degraded"`` / ``outcome: "not_applied"``. Non-derived
      refusals (points cap, a missing/unreadable limit, a gate fault, or
      ``graph_storage`` when record-first is NOT armed) still report
      ``closed``;
    - ``"unknown"`` — THIS REPORT could not complete its own check (its bounded
      count overran or the worker backlogged, the limits were not a mapping, the
      resource is not one it models). It is never a claim about the gate;
    - ``"not_applicable"`` — this transport/tenant has no quota gate at all
      (stdio, operator, selfhost), so a write cannot be refused for quota.
      ⛔ NOT the same fact as ``"open"``, and never spelled as one.

    WHY THIS EXISTS. Before it, a caller had no way to learn that the write path
    was closed except by attempting a write: ``health`` reports ``graph_size``,
    which is a DIFFERENT population measured in a different module, while the
    gate's predicate compares ``_count_resource(...)`` against ``max_points``.
    Measured live on #11892 (``graph_size`` 31,248 against a 25,000 cap) the two
    numbers look contradictory precisely because neither surface exposes the one
    that is enforced. The cost was paid by lanes that drafted a finding first, so
    this answers "may I record this?" BEFORE the work rather than at the refusal.

    ⛔ ``state`` IS A STRING ON PURPOSE. A tri-state boolean is a false-PASS
    trap: ``None`` is falsy, so ``if not writes_closed:`` reads "could not
    measure" as "writes are accepted" — the same class as #11153, where a CLI
    exited 0 on a refusal. The sibling ``backup_watcher`` block in
    ``hosted_api.health`` uses the identical ``state`` string shape for exactly
    this reason.

    ⛔ AN UNMEASURED VALUE IS ``None``, NEVER ``0``. ``points_used: 0`` reads as
    an empty graph and ``points_remaining: 0`` reads as a full one, so padding a
    failed read to a number manufactures a fact that nobody measured. The #3253
    ``graph_size_error`` rule and #9548's record counters ("an unread counter and
    a zero are different facts") are the precedent, and the failure shape here is
    their shape: ``None`` in every numeric field plus a non-empty ``error``.

    ⛔ IT AGREES WITH THE GATE BY BEHAVIOUR, and ``tests/test_11892_health_quota.py``
    is what holds that: it drives ``enforce_org_limit`` itself over the boundary
    table and asserts ``state == "closed"`` exactly when the gate refuses. This
    function deliberately re-states the gate's resolution rather than refactoring
    the money gate to share one code path — the gate carries ``slot_credit``, the
    derived ``documents`` branch and the ruled-dimension allowances, none of which
    this report models, so a refactor would change the surface it is measured
    against. The truth-table test is the guard instead of a comment nobody runs.

    ⛔ ONE MEASURED EXEMPTION TO THAT AGREEMENT, and it is a COLD-CACHE case:
    ``graph_storage``'s live meter (#15822) is process-local with a 60 s TTL, so a
    process that has not gated a write for this org since boot (and every peer
    machine in a multi-machine deployment) can report ``state: "open"`` here
    while the gate — which measures at the door — refuses. That is NOT a
    disagreement about a figure both surfaces read: this report may not measure
    it at all (arming a projection from a health probe is what
    ``_graph_storage_write_seams``'s read-only rule forbids), so the dimension
    comes back ``None`` and the report says so in ``dimension_unmeasured`` —
    ``state: "open"`` there means "the armed cap did not bind on a figure this
    call had", never "the gate would accept". A consumer that must know should
    read ``dimension_unmeasured`` beside ``state``; the field is additive and
    changes no existing meaning.

    ``error`` explains every state except ``open``, and also the ``closed`` shape
    a REACHED CAP produces (there the numbers themselves are the explanation).
    So ``error`` is ``None`` when the state is ``open``, and ``None`` when it is
    ``closed`` with ``points_used``/``points_limit`` measured. Consumers key on
    ``state``.

    ``timeout`` bounds the COUNT (default ``QUOTA_STATE_TIMEOUT``) on its own
    daemon worker — unless ``count_runner`` is supplied, which is what a caller
    that already bounds the WHOLE computation passes (``count_resource_now``), so
    the count does not nest a second submission into the single-slot worker.
    Never raises: 'health must always answer' is the contract this
    exists to serve, so every failure arm is a returned dict, not an exception.
    """
    def _unavailable(reason: str, state: str = "unknown") -> dict:
        return quota_state_unavailable(resource, reason, state=state)

    def _refused(reason: str) -> dict:
        return quota_state_refused(resource, reason)

    # ── 0. THIS FUNCTION'S OWN INPUTS. "Never raises" is a promise `health`
    # depends on, so a caller-supplied shape it cannot read is an `unknown`, not
    # an AttributeError. Measured before this guard: a non-dict `limits` escaped
    # as `AttributeError: 'list' object has no attribute 'get'` and an unhashable
    # `resource` as `TypeError: unhashable type` (fresh review of #12426, P2).
    if limits is not None and not isinstance(limits, dict):
        return _unavailable(
            f"the resolved limits are not a mapping "
            f"({type(limits).__name__}), so no boundary can be read")
    if not isinstance(resource, str):
        return _unavailable(
            f"resource {resource!r} is not a name this report can look up")
    if limits is None:
        return _unavailable(
            "no tenant org context on this transport, so the quota gate is a "
            "no-op here (stdio/operator/selfhost) — a write cannot be refused "
            "for quota", state="not_applicable")
    org_id = limits.get("org_id")
    if not org_id:
        return _unavailable(
            "the resolved limits carry no org_id, so there is no tenant whose "
            "quota could be enforced", state="not_applicable")
    # ── 1. THE GATE'S FIRST CHECK, and the one a report that skips it gets WRONG.
    # `enforce_org_limit` calls `enforce_allowances` BEFORE the point count
    # (#5331/#9567), so a refused or UNREADABLE ruled dimension refuses the write
    # whether or not a points cap is anywhere near. ⛔ "INERT BY DEFAULT" IS ABOUT
    # WHAT THE ALLOWANCE GATE REFUSES, NOT ABOUT WHAT IT READS: a fault in that
    # read is a `QuotaCheckError` **even with no allowance configured**
    # (``tortoise/allowance_gate.py``'s own header). Omitting this published
    # `open` for a tenant whose every write was refused — the exact false PASS
    # this report exists to remove, and it was caught in fresh review of #12426.
    try:
        # #15822: the LIVE figure — but READ-ONLY, and that is a decided trade-off.
        # ⛔ NO PROJECTION, NO DDL ON THIS PATH. The live meter attaches a
        # `FalkorProjection` when it needs a reading, and constructing one runs
        # `_auto_health_recover()` (which CREATES a missing graph) and
        # `_ensure_indexes()` (schema DDL) — so a health POLL holding the live
        # meter would mint graphs and run DDL for every org it reports on, on the
        # `QUOTA_STATE_TIMEOUT` path (#10749, review P2). The cache-only seam is
        # the same instrument the write door populated and the capacity notice
        # reads, so the report still cannot disagree with the gate; what it does
        # NOT do is measure. A COLD cache therefore reports this dimension as
        # UNMEASURED, which is `#13102`'s `unmeasured_is_unarmed` — the gate's own
        # declared answer when it holds no reading — rather than a borrowed
        # figure from an instrument the gate no longer acts on.
        from .allowance_gate import (
            cached_graph_storage_usable,
            discard_published_cache_fold_denial,
            enforce_allowances,
            make_cached_graph_storage_meter,
        )
    except Exception as exc:  # noqa: BLE001, RUF100 — the gate refuses in this state
        return _refused(
            f"the allowance gate is unavailable ({type(exc).__name__}: "
            f"{bounded_reason(str(exc))}) and the write gate treats that as a refusal")
    # ⛔ MEASURED AT MOST ONCE AND REUSED. The SAME reading object is handed to
    # both the gate and the breakdown, so the report cannot answer two questions
    # with two figures.
    storage_meter = make_cached_graph_storage_meter()
    try:
        storage_reading = storage_meter(org_id)
    except Exception:
        storage_reading = None
    breakdown = getattr(storage_reading, "per_graph_mb", None)
    # ⛔ WHEN A CAP IS CONFIGURED AND THE CACHE IS COLD, THE REPORT SAYS SO.
    # This path cannot measure (that would open a projection — the recorded
    # read-only decision above), so the storage dimension is UNMEASURED here and
    # the gate's own semantic for that is `unmeasured_is_unarmed` → the write is
    # SERVED. Reporting `open` alone would read as a measured green, which is the
    # false PASS this report exists to remove (#12426), so the dimension is named
    # in the payload instead of being silently absent.
    # ⛔ ARMED AND UNUSABLE, not merely "no object" (`review` of #15822). The
    # gate's test is `_enforce_each_dimension`'s armed check plus `_stale`, so:
    #   * a tier whose cap is `0` (`free`/`anon` carry 0 in `product/pricing.json`)
    #     is UNARMED via `zero_means_unarmed` — the cap can never bind, and
    #     naming it unmeasured would caveat every poll for a limit that does not
    #     exist;
    #   * a STALE cached reading (the gate's bound for this dimension is 24 h) is
    #     unmeasured too — the `open` that comes back is the gate's
    #     `unmeasured_is_unarmed`, not a measured green.
    cap_mb = limits.get("max_graph_storage_mb")
    armed_cap = cap_mb is not None and cap_mb != 0
    dimension_unmeasured = None
    if armed_cap and not cached_graph_storage_usable(storage_reading):
        dimension_unmeasured = _GRAPH_STORAGE_DIMENSION

    # #13829 / #16385: a truth-carried write on an armed record degrades the
    # DERIVED cache instead of refusing the write. Ask the gate with the same
    # declaration a truth_carried door makes, so this report describes the
    # write path a lane actually has. `denial` is the gate's OWN verdict
    # (returned as data #13134) — never a second calculation.
    cache_fold_denial = None

    def _finish(payload: dict) -> dict:
        payload = _with_dimension_breakdown(payload, breakdown)
        if cache_fold_denial is not None:
            payload = {
                **payload,
                "dimension": cache_fold_denial.dimension,
                "dimension_used": _dimension_figure(cache_fold_denial.used),
                "dimension_limit": _dimension_figure(cache_fold_denial.limit),
                "dimension_unit": _dimension_unit(cache_fold_denial.dimension),
                "dimension_estimated": (True if cache_fold_denial.estimated
                                       else None),
                "cache_fold": {
                    **cache_fold_denial.as_dict(),
                    "state": "degraded",
                },
                "cache_fold_degraded": True,
            }
        if dimension_unmeasured:
            payload = dict(payload)
            payload["dimension_unmeasured"] = dimension_unmeasured
        return payload
    try:
        record_first = _record_first_write_armed()
        cache_fold_denial = enforce_allowances(
            limits, org_id=org_id, resource=resource,
            truth_carried=record_first,
            meters={_GRAPH_STORAGE_DIMENSION: lambda _org: storage_reading},
            make_room=None,
            # ⛔ A REPORT IS NOT A SERVED WRITE (review P2). The gate is asked what
            # it WOULD decide; without this, every health poll counted as an
            # under-enforcement event in `unarmed_served_counts` (#9559's
            # broken-meter-vs-free-tier instrument) and logged "the write is
            # SERVED" for a write that never happened. The DECISION is unchanged —
            # this report publishes the same fact itself, as
            # `dimension_unmeasured`.
            silence_served=frozenset({_GRAPH_STORAGE_DIMENSION}))
        if cache_fold_denial is not None:
            # A health poll is read-only: consume the verdict it just published
            # so the worker thread's ContextVar never keeps a stale denial.
            discard_published_cache_fold_denial()
    except (QuotaExceededError, QuotaCheckError) as exc:
        _logger.error(
            "quota state: the allowance gate refuses (reporting closed): "
            "team=%s resource=%s error=%r", org_id, resource, exc)
        # ⛔ THE REFUSAL'S OWN FACTS TRAVEL WITH IT (#13526). Hoisting ``exc``'s
        # structured fields OUT of the exception and into the block is the whole
        # fix: they are the values the gate compared, they are already on the
        # exception (#4614), and a report that flattens them back into prose
        # publishes ``points_used: null`` + ``limit`` nowhere for a tenant who
        # is over a cap. ``QuotaCheckError`` carries none of them (it is a fault,
        # not a measured refusal), so its four fields stay ``None`` — and its
        # message stays BOUNDED here, because a fault's text is not ours to
        # trust with a health payload's size.
        facts: dict[str, object] = {}
        if isinstance(exc, QuotaExceededError):
            facts = {
                "dimension": exc.resource,
                "used": exc.used,
                "limit": exc.limit,
                "unit": _dimension_unit(exc.resource),
                "estimated": exc.estimated,
            }
        payload = quota_state_refused(
            resource,
            f"the ruled-dimension allowance gate raises for this write "
            f"({type(exc).__name__}: {bounded_reason(str(exc))})",
            **facts)
        # ⛔ ATTRIBUTION TRAVELS WITH THE REFUSAL (#16104). `_finish()` is the
        # ONLY place `dimension_breakdown` is attached, and it runs only on the
        # arms that return NORMALLY — so a refused report dropped the per-graph
        # attribution EXACTLY when the org is over its cap, which is the one
        # state where "which graph holds the bytes" decides an eviction
        # (#13989). The reading above is the SAME object the gate refused on
        # ("measured at most once and reused"), so this adds no measurement and
        # no second figure. ⛔ Only where the refusal carried the dimension's own
        # figures: a `QuotaCheckError` is a FAULT, not a measured refusal, and
        # its payload's numbers are `None` — attributing bytes beside them would
        # read as "this is why" when nothing was measured.
        if facts:
            payload = _with_dimension_breakdown(payload, breakdown)
        return payload
    except Exception as exc:  # noqa: BLE001, RUF100 — never escape the contract
        # ⛔ `closed`, not `unknown` (fresh review of #12426, round 5). An
        # UNEXPECTED raise here is not this report's own machinery failing in
        # isolation: `enforce_allowances` IS the write gate's FIRST check, so the
        # same exception escapes `_enforce_quota` and `_safe`'s generic
        # `except Exception` turns it into `ERR_QUOTA_SERVER` — i.e. NO write
        # completes. The count arm a few lines below already reports its own
        # unexpected raise as `closed` for exactly this reason. `unknown` stays
        # reserved for OUR budget expiry (`run_bounded_quota_state`), where the
        # gate has no such timeout and its answer may still land. Leaving this
        # `unknown` understated a refusal as a shrug — and round 5 measured the
        # classification UNPINNED: reclassifying this arm to `open` left both
        # this file and the 3-file regression set green (47 / 284 passed).
        _logger.error(
            "quota state: the allowance gate failed unexpectedly (reporting "
            "closed): team=%s resource=%s error=%r", org_id, resource, exc)
        return _refused(
            f"the allowance gate failed in an unexpected way "
            f"({type(exc).__name__}: {bounded_reason(str(exc))}), which the write path "
            f"surfaces as an error rather than a completed write")
    # ── 2. limit next, count last — the gate's own ORDER (it raises on a
    # missing/unreadable limit BEFORE it counts), so a data fault never costs a
    # graph round-trip here either.
    limit_key = _RESOURCE_LIMIT_KEYS.get(resource)
    if limit_key is None:
        if resource in GATEABLE_RESOURCES:
            # `documents` is gated through a DERIVED branch this report does not
            # model; saying "unknown resource" would misdescribe the gate.
            return _unavailable(
                f"resource {resource!r} is gated through a branch this report "
                f"does not model (e.g. `documents`' DERIVED cap), so it is "
                f"left unmeasured rather than guessed")
        return _unavailable(f"unknown quota resource {resource!r}")
    if limit_key not in limits:
        # #310 GAP-B: a MISSING key is fail-closed, and the gate REFUSES on it —
        # so this is `closed`, with the reason named. Only an explicit None is
        # UNLIMITED (#683), and the two must never be reported alike.
        return _refused(
            f"team limits missing {limit_key} for resource {resource!r} — the "
            f"gate refuses on a missing key (#310 GAP-B); only an explicit "
            f"null means unlimited (#683)")
    limit = limits.get(limit_key)
    if limit is not None:
        try:
            limit = int(limit)
        except (TypeError, ValueError, OverflowError):
            # #4051: an integer-formatted string is honoured, a float-formatted
            # one is not, and a limit nobody can read is never a pass — the gate
            # raises, so the honest state is `closed` with the field named.
            return _refused(
                f"team limits {limit_key} unreadable for resource "
                f"{resource!r} ({limit!r}) — the gate refuses (#4051)")
    if limit is None:
        # UNLIMITED. ⛔ Deliberately NO count: the gate returns before counting
        # here (#4010 — "must not build a graph handle to prove it"), and a
        # full-graph count on every `health` call to publish a number nothing
        # enforces is cost with no answer behind it (fresh review of #12426).
        # `points_limit: None` is what says "unlimited", so `points_used: None`
        # is not ambiguous with a failed read.
        return _finish(
            {"resource": resource, "state": "open", "points_used": None,
             "points_limit": None, "points_remaining": None, "error": None,
             **_NO_DIMENSION_FACTS})
    try:
        runner = count_runner or _bounded_resource_count
        used = runner(org_id, resource, sdk=sdk, timeout=timeout)
    except TimeoutError as exc:
        # OUR budget, not the gate's: `enforce_org_limit` has no count timeout, so
        # from here its answer is genuinely unknown (it may still land).
        return _unavailable(
            f"the {resource!r} count did not finish inside its budget "
            f"({bounded_reason(str(exc))}); the gate has no such timeout, so its own "
            f"answer is unknown from here")
    except Exception as exc:  # noqa: BLE001, RUF100 — the gate refuses in this state
        _logger.error(
            "quota state: the count raises (reporting closed, never 0): "
            "team=%s resource=%s error=%r", org_id, resource, exc)
        return _refused(
            f"the {resource!r} count raises for org {org_id} "
            f"({type(exc).__name__}: {bounded_reason(str(exc))}) and the gate refuses on a "
            f"failed count (fail-closed, #686)")
    if not isinstance(used, int) or isinstance(used, bool):
        # A non-numeric count is not a count. The gate would raise a bare
        # TypeError; publishing it as a number would be worse than `unknown`.
        return _unavailable(
            f"the {resource!r} count returned {type(used).__name__}, which is "
            f"not a count")
    if used >= limit:
        return _finish(
            {"resource": resource, "state": "closed", "points_used": used,
             "points_limit": limit,
             # A live over-cap tenant is the case this exists for, so clamp: a
             # negative "remaining" is not a headroom, it is a subtraction.
             "points_remaining": 0, "error": None,
             **_NO_DIMENSION_FACTS})
    return _finish(
        {"resource": resource, "state": "open", "points_used": used,
         "points_limit": limit, "points_remaining": limit - used,
         "error": None, **_NO_DIMENSION_FACTS})


def reset_quota_state_worker() -> None:
    """Drop the quota-state worker so the next count lazily starts a fresh one.

    The escape hatch the sibling counts have and this one originally lacked
    (fresh review of #12426, P2): a count wedged on a black-holed socket holds
    the pool's SINGLE slot, so every later ``health`` call submits behind it and
    ``health.quota`` reports ``unknown`` for the life of the process — bounded
    and fail-closed, but a permanently useless block until the next deploy. The
    wedged thread is a daemon and is abandoned, never joined, so this cannot pin
    interpreter exit.
    """
    from tortoise.monitoring import reset_daemon_worker
    reset_daemon_worker(QUOTA_STATE_WORKER_NAME)


def _bounded_resource_count(org_id: str, resource: str, sdk=None,
                            timeout: float | None = None) -> int:
    """``_count_resource`` on a DEDICATED daemon worker, bounded (#11892).

    RAISES on failure — the count's own error, the backlog refusal, or a
    ``TimeoutError`` naming the budget — so ``org_quota_state`` can turn every
    arm into the one ``unknown`` shape instead of a number nobody measured. The
    worker thread is abandoned, never cancelled (a daemon, so a stalled count
    cannot block interpreter exit), mirroring ``monitoring._bounded_graph_size``.

    ⛔ The timeout arm re-reads the FUTURE before concluding "overrun": the wait
    can expire after the count already landed, and reporting a completed count as
    an overrun is the same defect ``_bounded_graph_size`` records (#11962).
    """
    from tortoise.monitoring import daemon_worker

    budget = QUOTA_STATE_TIMEOUT if timeout is None else timeout
    # ⛔ POSITIONAL ONLY: ``_SingleSlotWorker.submit(fn)`` takes ONE argument —
    # no ``*args``, no ``**kwargs`` — so ``sdk=`` at the submit raises a
    # TypeError INSIDE it and every report becomes ``unknown`` (measured while
    # building this: "submit() got an unexpected keyword argument 'sdk'"). The
    # closure is what makes the call fit that signature.
    future = daemon_worker(QUOTA_STATE_WORKER_NAME).submit(
        lambda: _count_resource(org_id, resource, sdk=sdk))
    try:
        return future.result(timeout=budget)
    except TimeoutError as exc:
        if future.done() and not future.cancelled():
            landed = future.exception()
            if landed is not None:
                raise landed from landed.__cause__
            # The count COMPLETED inside the window: hand back the answer rather
            # than reporting a budget overrun that did not happen.
            return future.result()
        raise TimeoutError(
            f"quota state count exceeded its {budget}s budget") from exc


# ── Ask lane: shared budget bucket + bounded runner (#1987 Tasks 6/7/8) ────
#
# ⛔ RETIRED-BUT-RETAINED (#3849): every PRODUCT caller of this cluster — the
# hosted REST /v1/ask handler, the hosted MCP ask handler and the selfhost
# /ask handler — was removed with the ask product surface, so no product path
# reaches it today (the eval-only lane, tortoise/ask_lane.py, is unbudgeted).
# Its one remaining caller is a test: tests/test_quota.py pins
# `run_ask_bounded`'s exec-floor guarantee, so the #3849 §7 D5 purge has to
# move or drop that test with it. The comments below that name the removed
# handlers are kept as the record of what the bounds were.
#
# The ONE shared per-org per-minute LLM budget for the ask lane, used by
# BOTH the hosted REST handler and the hosted MCP handler (no duplicated
# prune/check/append logic — mcp_server.py imports ``tortoise.quota``). The
# bucket is bounded: idle org keys are pruned under a TTL + LRU cap so
# memory stays bounded under N-orgs-ask-once / M-orgs-idle, and a
# reactivated org starts clean (P2-15).

import collections  # noqa: E402
import contextlib  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

_ASK_BUDGET_TTL_S = 300.0       # idle org bucket expiry
_ASK_BUDGET_MAX_ORGS = 1024    # LRU bound on the bucket dict
_ask_llm_budget: collections.OrderedDict[str, list[float]] = \
    collections.OrderedDict()
_ask_budget_lock = threading.Lock()


def _selfhost_transport_active() -> bool:
    """The transport-keyed selfhost exemption channel (tortoise/transport.py
    — the SELFHOST_ORG_ID VALUE is never the exemption key)."""
    from tortoise.transport import _selfhost_transport
    return _selfhost_transport.get()


def ask_llm_budget_available(org_id: str | None) -> bool:
    """True if this org still has ask LLM budget this minute.

    Exemptions (always allowed): ``not org_id`` (stdio/None — mirroring
    ``_analyze_llm_budget_available``'s ``if not org_id: return True``,
    mcp_server.py) AND the selfhost-transport signal
    (``_selfhost_transport.get()`` — stdio + selfhost MCP modes are
    unbudgeted). A hosted org with the RAW id "selfhost" is budget-charged
    (the exemption is transport-keyed, never value-keyed).

    Prune → check → append (never pop between check and append — that
    orphans the appended timestamp and silently disables the budget).
    """
    if not org_id or _selfhost_transport_active():
        return True
    now_ts = time.monotonic()
    with _ask_budget_lock:
        bucket = _ask_llm_budget.get(org_id)
        if bucket is None:
            bucket = []
        # prune stale entries for THIS org (equal/sub-second timestamps
        # safe — monotonic, no index errors)
        bucket[:] = [ts for ts in bucket if now_ts - ts < 60.0]
        if len(bucket) >= MAX_ASK_LLM_PER_MIN:
            return False
        bucket.append(now_ts)
        _ask_llm_budget[org_id] = bucket
        _ask_llm_budget.move_to_end(org_id)
        # TTL + LRU bound: drop expired/least-recently-used org keys
        expired = [k for k, v in _ask_llm_budget.items()
                   if v and now_ts - v[-1] >= _ASK_BUDGET_TTL_S]
        for k in expired:
            del _ask_llm_budget[k]
        while len(_ask_llm_budget) > _ASK_BUDGET_MAX_ORGS:
            _ask_llm_budget.popitem(last=False)
    return True


def _reset_ask_budget_for_tests() -> None:
    """Test seam — clears the shared ask budget bucket."""
    with _ask_budget_lock:
        _ask_llm_budget.clear()


def ask_budget_retry_after(org_id: str | None) -> float:
    """Seconds until the org's ask budget window self-heals (Retry-After
    for the 429 ``quota_exceeded`` response — ≈ the prune delay; 0 when no
    budget was consumed)."""
    if not org_id:
        return 0.0
    now_ts = time.monotonic()
    with _ask_budget_lock:
        bucket = _ask_llm_budget.get(org_id) or []
        if not bucket:
            return 0.0
        oldest = min(bucket)
        return max(0.0, 60.0 - (now_ts - oldest))


# ── #4051 §3.1: the per-org commit ingest budget ────────────────────────
# A weighted (bytes) window, so it cannot reuse ``rate_buckets._bucket_route``
# as-is: that primitive compares ``len(bucket) >= limit`` on per-request
# timestamp entries, which cannot express "the SUM of these charges". What it
# CAN do — and what this store therefore copies rather than inventing — is its
# documented capacity policy (``tortoise/rate_buckets.py``, #3124/#2866): an
# ACTIVE key is NEVER evicted, because evicting one resets a victim's consumed
# budget (the fail-open shape #2866 rejects as alternative C); only buckets
# with no in-window charges are reclaimed, head-first; and a new key arriving
# at a full store is charged to ONE shared overflow bucket instead of growing
# the store, refused only when that overflow is spent too.
#
# The bucket stores ``(timestamp, org_id, charge_bytes)`` because the WINDOW
# TOTAL is the quantity compared against the allowance — both the sum and the
# oldest entry's age are needed on a refusal (``used`` and ``Retry-After``),
# and both come from the ONE locked read that refused (#4614). The org field is
# the PER-KEY OVERFLOW ATTRIBUTION ``rate_buckets.py`` records as closing a
# known fail-open regression (#3124 review): the shared overflow holds charges
# for several orgs, so without attribution (a) a refusal would report OTHER
# orgs' bytes as the caller's own ``used``, and (b) an org that spent the
# overflow could graduate to a fresh owned bucket the moment ANY slot freed and
# obtain a SECOND full allowance inside one window — the exact defect
# ``test_sticky_overflow_blocks_a_second_budget`` pins there, re-pinned here.
_COMMIT_INGEST_WINDOW_S = 60.0
#: Owned-key cap, matching ``RateLimitMiddleware.MAX_BUCKETS`` — the repo's own
#: bound on a per-process bucket store.
_COMMIT_INGEST_MAX_ORGS = 10_000
#: The ONE shared overflow bucket a new org is charged to when the owned store
#: is full of ACTIVE buckets. A sentinel that cannot collide with an org id
#: (those come from the auth layer; none contains a NUL).
_COMMIT_INGEST_OVERFLOW_KEY = "\x00commit-ingest-overflow"
_commit_ingest_budget: collections.OrderedDict[
    str, list[tuple[float, str, int]]] = collections.OrderedDict()
_commit_ingest_lock = threading.Lock()


class IngestAdmission(collections.namedtuple(
        "IngestAdmission", "allowed used limit retry_after scope")):
    """One per-org ingest-budget decision — allowed, and the numbers compared.

    A decision, not a predicate, because the 429 must report ``used``/``limit``
    and a ``Retry-After`` that come from the SAME read that refused (#4614:
    a refusal is a structured state; a second read could disagree with the
    first under concurrency).

    ``scope`` names WHICH allowance the decision was made against:

    * ``"org"`` — the org's own bucket. ``used`` is the org's own spend and the
      numbers in the refusal describe the caller's traffic.
    * ``"process"`` — the SHARED overflow bucket, used only when the owned
      store is full of active orgs (the fail-closed flood regime). ``used`` is
      still THIS org's own spend in it, which can legitimately be ``0``: the
      refusal is then about the instance's shared capacity, not about anything
      the caller wrote. A client branching on ``used >= limit`` would misread
      that as its own overrun, so the scope — not the number — is the signal.
    """

    __slots__ = ()


def _commit_ingest_owned_count(store) -> int:
    """Org-keyed buckets in ``store`` — the ONE shared overflow bucket does not
    consume a slot (``rate_buckets._bucket_owned_count``, same policy)."""
    return len(store) - (1 if _COMMIT_INGEST_OVERFLOW_KEY in store else 0)


def _commit_ingest_reclaim(store, now_ts: float) -> None:
    """Drop only buckets with no IN-WINDOW charges — the head, while it lasts.

    ``rate_buckets.py``'s documented policy, kept rather than re-invented: an
    active key is never evicted (that would hand a throttled org a fresh
    minute). Last-charge ordering (``move_to_end`` on every charge) makes the
    head the least-recently-charged key, so stopping at the first bucket that
    still holds an in-window charge is provably safe — every later key was
    charged at least as recently. Bounded work: no store-wide iteration on any
    charge.
    """
    while store:
        head_key = next(iter(store))
        head = store[head_key]
        head[:] = [e for e in head
                   if now_ts - e[0] < _COMMIT_INGEST_WINDOW_S]
        if head:
            return
        del store[head_key]


def commit_ingest_admit(org_id: str | None, charge_bytes: int) -> IngestAdmission:
    """Charge ``charge_bytes`` against the org's rolling-60s ingest allowance.

    ⚠️ ONE WINDOW FOR BOTH SESSION WRITE LANES (#4051 §3.1). The name follows
    the documented operator knob (``TORTOISE_COMMIT_INGEST_BYTES_PER_MIN``,
    ``docs/capacity.md`` §3) and predates the second caller: since the capture
    lane was wired, ``POST /v1/sessions`` charges the SAME per-org window as
    ``POST /v1/sessions/commit`` (``hosted_api.capture_ingest_charge_bytes``).
    Alternating endpoints therefore cannot buy a second allowance — the
    allowance is per ORG and per WINDOW, not per route. A caller that adds a
    third write lane must charge this same window rather than add a constant.

    Exemptions:

    * ``not org_id`` (stdio/operator) is unbounded — it mirrors
      ``enforce_org_limit``'s ``if not org_id: return`` and
      ``_check_org_limit``'s "internal/no-org context — skip".
    * a SINGLE request larger than the whole allowance is ADMITTED AND
      RECORDED when the window is EMPTY. Refusing it (with a Retry-After) would
      tell a client to retry a request that can never fit — an unbreakable loop
      that only appears if an operator sets
      ``TORTOISE_COMMIT_INGEST_BYTES_PER_MIN`` below a route's body cap — 8 MiB
      for commit, 16 MiB for capture
      (``body_limits.CAPTURE_SESSION_MAX_BYTES``), which is ABOVE the default
      10 MiB allowance, so a legitimate max-size capture exceeds the whole
      window and is admitted only while that window is EMPTY (#11218).
      Admitting it once spends the window, so the NEXT request is throttled: at
      most one over-sized request per window, never an unlimited stream of
      them (which is why the ``used == 0`` condition is load-bearing, not a
      detail — without it every over-sized request would be admitted).

    A REFUSED charge is not appended, so a client parked at the boundary is not
    pushed further away from recovery by each futile retry.

    The SHARED-overflow regime keeps ``rate_buckets.py``'s per-key attribution
    (#3124 review), which is what makes the two numbers below honest rather
    than merely conservative:

    * the ADMISSION predicate compares the whole target bucket against the
      allowance, so the overflow cannot be over-subscribed by many orgs adding
      one charge each (the shared capacity ``rate_buckets`` documents);
    * ``used`` is what THIS ORG spent — an owned bucket is entirely its own,
      and in the shared overflow only entries attributed to this org count. A
      refusal therefore never names another tenant's bytes, and a fresh org
      refused because the shared bucket is spent reports ``used`` 0 (the truth:
      it spent nothing; the store is full, which is the fail-closed overflow
      class both stores accept) — and the returned ``scope`` is ``"process"``,
      so a client never reads ``used: 0`` as an overrun of its own;
    * an org is STICKY in the overflow while its own charges are in-window, so
      freeing one slot cannot hand it a second full allowance.
    """
    limit = MAX_COMMIT_INGEST_BYTES_PER_MIN_PER_ORG
    charge = max(0, int(charge_bytes))
    if not org_id:
        return IngestAdmission(True, 0, limit, 0.0, "org")
    now_ts = time.monotonic()
    with _commit_ingest_lock:
        store = _commit_ingest_budget
        key = org_id
        if key != _COMMIT_INGEST_OVERFLOW_KEY and key not in store:
            _commit_ingest_reclaim(store, now_ts)
            overflow = store.get(_COMMIT_INGEST_OVERFLOW_KEY)
            if overflow is not None:
                overflow[:] = [e for e in overflow
                               if now_ts - e[0] < _COMMIT_INGEST_WINDOW_S]
            # STICKY PER ORG, never store-wide: an org with its OWN in-window
            # overflow charges stays in the overflow until they expire (no
            # second allowance), while an org with none takes a free slot at
            # once (a store-wide rule would deny every fresh org for the rest
            # of the window once the overflow held any charge). Both halves are
            # ``rate_buckets._bucket_route``'s #3124 rule, restated for a
            # weighted bucket.
            sticky = overflow is not None and any(e[1] == org_id
                                                  for e in overflow)
            if sticky or (_commit_ingest_owned_count(store)
                          >= _COMMIT_INGEST_MAX_ORGS):
                key = _COMMIT_INGEST_OVERFLOW_KEY
        bucket = store.get(key)
        if bucket is None:
            bucket = []
        # prune THIS bucket's expired charges, then sum what is in-window
        bucket[:] = [e for e in bucket
                     if now_ts - e[0] < _COMMIT_INGEST_WINDOW_S]
        # ``bucket_used`` is the capacity predicate (for the shared overflow it
        # is EVERY org's charges: one shared bucket, one allowance). ``used`` is
        # what THIS org spent — the number a refusal reports, so it never names
        # another tenant's bytes.
        bucket_used = sum(e[2] for e in bucket)
        used = (bucket_used if key != _COMMIT_INGEST_OVERFLOW_KEY
                else sum(e[2] for e in bucket if e[1] == org_id))
        scope = ("process" if key == _COMMIT_INGEST_OVERFLOW_KEY else "org")
        # ADMIT when the window has room, and ALSO when this single request is
        # bigger than the whole allowance AND the window is empty (the
        # over-sized case: see the docstring — once per window, never forever).
        if bucket_used + charge <= limit or (bucket_used == 0
                                            and charge > limit):
            bucket.append((now_ts, org_id, charge))
            store[key] = bucket
            store.move_to_end(key)
            return IngestAdmission(True, used + charge, limit, 0.0, scope)
        # RETRY-AFTER: the wait until ENOUGH of the window has expired for
        # THIS charge to fit — not until the OLDEST entry expires. Expiry is
        # oldest-first and the charges are uneven, so `window - age(oldest)`
        # promises a wait after which the request still does not fit, and a
        # client honouring the header exactly is refused again (measured:
        # 10 B at t+0 and 900 B at t+2 against a 1,000 B allowance left a
        # 500 B request needing the t+2 entry to expire at t+62, while the
        # header said 2 s at t+60). Walk the bucket oldest-first, subtracting
        # each charge until the request fits, and answer for THAT entry. A
        # charge larger than the whole allowance never fits this way; it ages
        # out with the window, and the `used == 0` rule above admits it at
        # once when the window empties.
        remaining = bucket_used
        retry_ts = bucket[-1][0] if bucket else now_ts
        for entry_ts, _owner, entry_charge in bucket:
            remaining -= entry_charge
            retry_ts = entry_ts
            if remaining + charge <= limit:
                break
        retry_after = max(0.0, _COMMIT_INGEST_WINDOW_S - (now_ts - retry_ts))
        # Keep the pruned bucket so the org's remaining window still ages out.
        if bucket:
            store[key] = bucket
        return IngestAdmission(False, used, limit, retry_after, scope)


def _reset_commit_ingest_budget_for_tests() -> None:
    """Test seam — clears the per-org commit ingest window.

    The window is PROCESS state keyed by org_id, so a test that spends an
    org's minute must not 429 the next test in the same process (the same
    hazard the ask lane's ``_reset_ask_budget_for_tests`` exists for).
    ``tests/conftest.py`` calls this per test.
    """
    with _commit_ingest_lock:
        _commit_ingest_budget.clear()


class AskInFlightLimitError(Exception):
    """Per-org in-flight cap hit (4 concurrent) — mapped to 429
    ``in_flight_limit`` by the ask handlers (removed in #3849 — no handler
    maps it any more, though the retained ``run_ask_bounded`` still raises
    it; see the RETIRED note on this cluster)."""


class AskBoundedTimeoutError(Exception):
    """The bounded ask section exceeded ``_ASK_TIMEOUT_S`` (semaphore queue
    OR the reader call) — mapped to 504 ``timeout`` by the ask handlers
    (removed in #3849 — no handler maps it any more, though the retained
    ``run_ask_bounded`` still raises it and tests/test_quota.py pins that;
    see the RETIRED note on this cluster)."""


#: Ask-lane bounds (#1987 Task 7): global semaphore, per-org in-flight cap,
#: and the injectable module-level timeout (monkeypatched in tests — no real
#: 60s sleeps).
_ASK_TIMEOUT_S = 60
_ASK_EXEC_FLOOR_S = 5.0     # a started ask is guaranteed >= this much execution time
_ASK_GLOBAL_SEMAPHORE_SIZE = 8
_ASK_ORG_IN_FLIGHT_CAP = 4

#: Loop-safe semaphore/in-flight state: keyed by the RUNNING loop object via
#: a weak-keyed dict (entries die with their loop — a recreated loop rebinds
#: cleanly; the size bound is one entry per live loop). Never a module-level
#: ``asyncio.Semaphore`` bound to the first loop it is awaited in (the
#: mcp_server.py hazard, P1-8/P2-8).
import weakref  # noqa: E402 — the state helpers import it lazily too

_ask_loop_state: weakref.WeakKeyDictionary = None  # type: ignore[assignment]
_ask_loop_state_lock = threading.Lock()


def _ask_state_for_loop(loop):
    import weakref
    global _ask_loop_state
    if _ask_loop_state is None:
        _ask_loop_state = weakref.WeakKeyDictionary()
    with _ask_loop_state_lock:
        st = _ask_loop_state.get(loop)
        if st is None:
            import asyncio
            st = {"sem": asyncio.Semaphore(_ASK_GLOBAL_SEMAPHORE_SIZE),
                  "in_flight": collections.Counter()}
            _ask_loop_state[loop] = st
        return st


def _reset_ask_loop_state_for_tests() -> None:
    """Test seam — drops the loop-keyed semaphore/in-flight state."""
    import weakref
    global _ask_loop_state
    with _ask_loop_state_lock:
        _ask_loop_state = weakref.WeakKeyDictionary()


def _call_sync(fn, args, kwargs):
    """Thread-pool trampoline: ``run_ask_bounded`` runs the SYNC ask lane
    (retrieval + annotation + reader) in an executor thread."""
    return fn(*args, **kwargs)


def ask_in_flight_capacity(org_id: str | None) -> bool:
    """True when the per-org in-flight ask cap still has room (or org_id
    is None). A cheap pre-check for the budget gates (#1987 P2): a request
    that ``run_ask_bounded`` will reject with 429 ``in_flight_limit`` must
    not burn a budget slot. Best-effort — a benign race can still charge a
    slot that later 429s, but the common full-cap case is skipped."""
    if not org_id:
        return True
    import asyncio
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return True
    st = _ask_state_for_loop(loop)
    return st["in_flight"][org_id] < _ASK_ORG_IN_FLIGHT_CAP


async def run_ask_bounded(fn, org_id: str | None, *args, **kwargs):
    """Shared bounded ask runner (#1987 Task 7/8/9) — the ONE wrapper the
    hosted HTTP handler, the hosted MCP handler, and the selfhost REST
    handler all awaited (all three removed in #3849, so no product caller
    reaches it any more; its one remaining caller is ``tests/test_quota.py``,
    which pins the exec-floor guarantee — see the RETIRED note on this
    cluster).

    Bounds: global ``asyncio.Semaphore(8)`` + ``asyncio.wait_for(_ASK_TIMEOUT_S)``
    wrapping the FULL bounded section (semaphore acquire + the to_thread
    reader call) — total per-request latency is capped at ``_ASK_TIMEOUT_S``;
    a request queued behind 8 in-flight past the budget 504s (bounded, never
    an unbounded queue wait). The per-org in-flight cap (4) lives INSIDE
    this wrapper (shared by HTTP + MCP): the counter increments ON ENTRY
    (BEFORE ``Semaphore.acquire`` — queued asks count toward the org's cap
    while waiting) and is released on the ``to_thread`` future's COMPLETION
    (an ``add_done_callback`` — release on completion, NOT on ``wait_for``
    firing: a timed-out ask keeps its slot until the thread finishes, so a
    504 burst cannot leak counters/slots and the follow-up ask succeeds).

    The acquire-cancelled path (wait_for fires during the queue wait — no
    future exists) decrements the counter in the wrapper's finally.

    Raises ``AskInFlightLimitError`` (per-org cap), ``AskBoundedTimeoutError``
    (504), or the underlying exception from ``fn``.
    """
    import asyncio
    loop = asyncio.get_running_loop()
    st = _ask_state_for_loop(loop)
    sem = st["sem"]
    inflight = st["in_flight"]
    # ``_sdk_org_id`` is the bound SDK lane's metering org_id (hosted
    # HTTP/MCP handlers pass the org; selfhost passes None; that SDK entry
    # point was removed in #3849) — stripped here
    # so ``fn`` receives it WITHOUT colliding with this wrapper's
    # own ``org_id`` (the in-flight-cap key).
    fn_kwargs = dict(kwargs)
    sdk_org_id = fn_kwargs.pop("_sdk_org_id", org_id)
    if sdk_org_id is not None:
        fn_kwargs["org_id"] = sdk_org_id
    # contextvars do NOT propagate to run_in_executor worker threads (3.12,
    # empirically confirmed) — capture the selfhost-transport flag HERE (the
    # asyncio context) and thread it through so the executor-thread metering
    # exemption is honored (never a phantom :MeteringRecord).
    from tortoise.transport import _selfhost_transport
    if _selfhost_transport.get():
        fn_kwargs["_selfhost_transport"] = True
    if org_id:
        if inflight[org_id] >= _ASK_ORG_IN_FLIGHT_CAP:
            raise AskInFlightLimitError(
                f"team {org_id!r} in-flight ask cap reached "
                f"({_ASK_ORG_IN_FLIGHT_CAP})")
        inflight[org_id] += 1
    future = None
    t_start = time.monotonic()
    # The SEMAPHORE-ACQUIRE window is bounded by the REMAINDER of the total
    # budget after reserving the execution floor: a request that cannot be
    # acquired within ``_ASK_TIMEOUT_S - _ASK_EXEC_FLOOR_S`` 504s at acquire
    # WITHOUT starting (no wasted model call).
    acquire_timeout = max(0.0, _ASK_TIMEOUT_S - _ASK_EXEC_FLOOR_S)
    try:
        try:
            await asyncio.wait_for(sem.acquire(), timeout=acquire_timeout)
        except (TimeoutError, asyncio.CancelledError) as e:
            # wait_for fired during the queue wait — no future exists; the
            # counter decrements here (never a leaked counter).
            if org_id:
                inflight[org_id] -= 1
            if isinstance(e, asyncio.TimeoutError):
                raise AskBoundedTimeoutError(
                    f"ask queued past {acquire_timeout}s (8 in flight)") from e
            raise
        try:
            future = loop.run_in_executor(None, _call_sync, fn, args, fn_kwargs)
        except BaseException:
            # loop closed/shutting down → run_in_executor raises SYNCHRONOUSLY
            # (no future, no done-callback): release the slot + counter NOW.
            with contextlib.suppress(Exception):
                sem.release()
            if org_id:
                inflight[org_id] -= 1
            raise

        def _release(_fut) -> None:
            with contextlib.suppress(Exception):  # best-effort release — never blocks
                sem.release()
            if org_id:
                inflight[org_id] -= 1

        future.add_done_callback(_release)
        # The SECOND window uses the REMAINING budget (the acquire above may
        # have already consumed part of it) — total per-request latency is
        # truly capped at ``_ASK_TIMEOUT_S``.
        remaining = max(0.0, _ASK_TIMEOUT_S - (time.monotonic() - t_start))
        try:
            return await asyncio.wait_for(asyncio.shield(future),
                                          timeout=remaining)
        except TimeoutError as e:
            raise AskBoundedTimeoutError(
                f"ask exceeded {_ASK_TIMEOUT_S}s") from e
    except AskInFlightLimitError:
        raise
    except AskBoundedTimeoutError:
        raise
    except BaseException:
        # the future's done-callback releases slot + counter on completion
        raise
