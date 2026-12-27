"""The ONE writer for decision edge wiring — shared by `graph-scripts/decide.py`
and `tortoise decide` (`tortoise/__main__.py::_cmd_decide`).

#6671 — IDEMPOTENT OPERATOR WIRING

`create_point` is written with `dedup=True` (content hash), so POINTS converge
across runs. `create_operator` is NOT idempotent — it mints a fresh operator
Point on every call — and both decide entry points used to key a `created_ops`
cache per run only, so a second run re-created the whole edge set. Because
`mitigate_operator` is idempotent PER OPERATOR, the two runs' mitigations landed
on different copies: run-1 edges damped, run-2 edges at full weight, both read
by EP. Measured on #6671 (script) with a 2-edge decision: 4 operators after two
runs, option confidence 0.5736 → 0.5184 (14 → 19 EP iterations). Measured on
#9631 (CLI) with the same decision: 3 → 6 operators, 1 → 2 mitigations, opt:a
0.6592 → 0.6756. There is NO edge-delete API, so that pollution is irreversible.

#9631 — ONE MODULE, NO DRIFT

The script's fix was hoisted HERE and both entry points call it. The alternative
— a third hand-maintained copy of the lookup — is how the CLI kept the defect
after the script was fixed: a reviewer found the untouched implementation, and a
second copy would drift the same way again.

The identity used here is the graph's own operator shape, not a second model:
`create_operator` wires `(source)-[:INPUT {idx:0}]->(op)` and
`(op)-[op_type|hasPart {idx:n>0}]->(target)`, for ANY accepted op_type
(IMPL/NAND and the part/whole family, whose bridge is mirrored as `hasPart`).
`label` is part of the identity — two edges with different Layer-3 predicates
over the same triple are two claims. The endpoint labels are deliberately NOT
in the identity: the write door admits :Point/:Subject/:Object/:Event endpoints
(#7902), so anchoring on `:Point` would miss a Subject/Object endpoint and
duplicate the very edge this guards.

#15147 — EVERY READ HERE IS `ro_query`, NEVER `query`

All four Cypher statements in this module are READS (a menu, a selection, an
operator lookup and its edge count). They use `GRAPH.RO_QUERY`, because
`GRAPH.QUERY` CREATES the graph when the key is absent — the rule `sdk.py` states
for every read (`tortoise/sdk.py:22035`) — and because RO_QUERY refuses a write
outright, so a future edit that turns one of these into a mutation fails loudly
instead of silently writing (FalkorDB, *GRAPH.RO_QUERY*: "runs a read-only
openCypher query … returns an error if the query attempts any write").
`tools/sdk_privatise.py --check` counts an untyped `.query(` receiver as residue
and RATCHETS that count, so `query` on `proj.g` is also a red on `surface-guard`.
"""
from __future__ import annotations

import contextlib
import re

# ═══════════════════════════════════════════════════════════════════════════
# #15147 S5 — WHAT THE DECISION'S NODES ARE (one implementation, both doors)
#
# Both decide entry points used to mint THREE kinds the model does not have:
# `option` for a candidate, `criterion` for a criterion and `evidence` for a
# finding. `#14910` settled that those are ROLES, never kinds, and the kind
# vocabulary never declared them — so both doors wrote an idiom no reader could
# resolve, and the ranks they produced came from claims outside the evidence
# set (a `criterion` kind escaped the EP calibration gate that `statement` is
# subject to, so the old flow ranked on uncalibrated claims and the escape was
# invisible).
#
# The replacement is the model (`docs/plans/2026-12-03-decision-process-and-options.md`):
#
#   * an OPTION is any ENTITY playing that role. A candidate that does not
#     exist yet is a `draft` entity; one that already exists is named by id and
#     is never re-minted or re-labelled.
#   * a CRITERION and a FINDING are claims, so they are `statement` Points.
#     Evidence proper is the `:Source` behind a claim, never a node kind.
#
# ⛔ HOISTED HERE, not copied into both callers: the #9631 defect above is
# exactly what a second hand-maintained copy of this logic does.
# ═══════════════════════════════════════════════════════════════════════════

#: The Object kind a freshly-minted option gets when the caller names none.
#: Size picks the kind, the ROLE does not (the design note §2): a small "do" is
#: a `WorkItem` (core; `dev:issue` is its subclass) and a large one is a
#: `Project` (core; `dev:epic` is its subclass), so a caller with a large option
#: declares `{"kind": "Project"}`.
DEFAULT_OPTION_KIND = "WorkItem"

#: A not-yet-real candidate is a DRAFT entity — what makes "considered and never
#: committed" a state rather than a cleanup problem, and what lets the candidate
#: pool filter itself. ⚠️ A draft is EP-INERT in the COMMITTED calculation, so a
#: draft-only pool ranks nothing: ranking drafts read-only is the scenario's job
#: (#15147 S8). A caller comparing things that already exist declares
#: `{"status": "live"}`.
DEFAULT_OPTION_STATUS = "draft"

#: The credibility a criterion/finding gets when the caller names none. ⛔ THE
#: WORD IS NOT A BETA(3,1) BASELINE, and an earlier version of this comment said
#: it was (#15147 review P3). Measured on a `statement`, which is what a
#: criterion IS after #14910:
#:
#:   credibility="medium" → credibility=T2, baseline_source="set-by-author",
#:                           ep_alpha=1.1, ep_beta=1.0
#:   omitted            → credibility=None, baseline_set=None, ep_alpha=None
#:                           → `compute_confidence` raises CalibrationError
#:
#: The Beta(3,1) `system-default` provision is granted only to the decide-part
#: kinds (`DECIDE_PART_KINDS`, #2199) — exactly the kinds this writer no longer
#: mints — so for a `statement` the word is ONE weak evidence body over the flat
#: Beta(1,1) (#398, owner ruling 2026-10-12), and omitting it is a REFUSAL, not a
#: default. So the word must be passed EXPLICITLY: it is the minimum that keeps
#: the EP calibration gate (#1157/#9063) from refusing the ranking, and it is a
#: WEAKER prior than the retired `criterion` kind's Beta(3,1) — a real
#: consequence of retiring the kind, stated here rather than implied.
DEFAULT_CLAIM_CREDIBILITY = "medium"


def create_decision_nodes(sdk, options: dict, criteria: dict,
                          findings: dict, *,
                          report=None
                          ) -> tuple[dict[str, str], dict[str, str],
                                     dict[str, str]]:
    """Create the decision's nodes; return ``(id_by_key, option_ids, statuses)``.

    ``id_by_key`` maps EVERY input key (options and claims) to its graph id, so
    the edge resolver in either caller is unchanged; ``option_ids`` is the
    option subset — the ranking population and the menu; ``statuses`` is what
    each option's lifecycle word **IS IN THE GRAPH** — the STORED word, for a
    minted entity and for one named by id (where it is read back; `"existing"`
    means the read failed, i.e. UNKNOWN, not "not a draft") — because an object
    write never rewrites `status` on a re-run. A caller that has to explain an
    empty ranking can then name the real cause instead of guessing one.

    ``report`` is an optional ``callable(str)`` for the caller's own progress
    line — the two doors print differently and that is not this module's
    business.
    """
    say = report or (lambda _line: None)
    id_by_key: dict[str, str] = {}
    option_ids: dict[str, str] = {}
    statuses: dict[str, str] = {}

    for pid, spec in (options or {}).items():
        # An EXISTING entity, named by id: "an existing option is whatever it
        # already is". Never re-minted, never re-labelled.
        if isinstance(spec, dict) and spec.get("id"):
            node_id = str(spec["id"])
            option_ids[pid] = id_by_key[pid] = node_id
            # ⛔ THE STORED WORD, not a placeholder (#15147 review P3). The
            # caller's cause-derivation distinguishes a draft-inert pool from a
            # calibration refusal, and the old placeholder `"existing"` told it
            # nothing — so an EXISTING `draft` (declared live, which the clobber
            # guard declines to apply) was reported as "not a draft-inertness
            # issue" while it was exactly that. A read failure degrades to
            # `"existing"`, which the caller now treats as UNKNOWN rather than
            # as evidence of anything.
            stored = "existing"
            try:
                stored = sdk._get_entity(node_id).get("status") or "existing"
            except Exception as e:  # a read failure must not lose the option
                say(f"  ⚠ {pid}: could not read the stored status ({e})")
            statuses[pid] = stored
            say(f"  ✓ {pid} → {node_id} (existing entity, {stored})")
            continue
        if isinstance(spec, dict):
            text = str(spec.get("text") or spec.get("name") or "")
            kind = spec.get("kind") or DEFAULT_OPTION_KIND
            status = spec.get("status") or DEFAULT_OPTION_STATUS
        else:
            text, kind, status = str(spec), DEFAULT_OPTION_KIND, DEFAULT_OPTION_STATUS
        if not text:
            say(f"  ⚠ {pid}: no text/name — skipped")
            continue
        try:
            node = sdk.create_entity(
                "object", text, objectKind=kind, status=status)["node"]
            option_ids[pid] = id_by_key[pid] = node["id"]
            # ⛔ THE STORED WORD, never the requested one. An entity's object
            # write MERGEs on the node id and its ON MATCH lane deliberately
            # never rewrites `status` (the clobber guard,
            # `projection/entities.py` — *"status ON CREATE only — ON MATCH never
            # touches it (a re-mention cannot reset superseded→live)"*). So a
            # re-run that declares `{"status": "live"}` over an existing `draft`
            # LEAVES IT draft, and recording the requested word here made the
            # caller's empty-ranking diagnosis print *"This is not a
            # draft-inertness issue"* while it was exactly that (#15147 review
            # P3-6b — a false diagnosis is worse than none, which is that
            # caller's own standard). The returned node already carries the
            # stored word; measured, not assumed: a re-run returns
            # `node["status"] == "draft"`.
            stored = node.get("status") or status
            statuses[pid] = stored
            if stored != status:
                say(f"  ✓ {pid} → {node['id']} ({kind}, still {stored} — "
                    f"already existed; requested {status} is NOT applied in "
                    "place, #1350's clobber guard)")
            else:
                say(f"  ✓ {pid} → {node['id']} ({kind}, {stored})")
        except Exception as e:  # one bad option must not lose the others
            say(f"  ⚠ {pid}: {e}")

    for pid, spec in {**(criteria or {}), **(findings or {})}.items():
        # D4 Option A (#16673): an EXISTING entity named by id serves directly
        # as a criterion — a Goal (`core:goal`), Rule, Standard, Budget,
        # Requirement or CustomerProblem is wired as-is, WITHOUT minting a
        # duplicate shadow `statement` Point. Parallel to the option id path
        # above: never re-minted, never re-labelled.
        if isinstance(spec, dict) and spec.get("id"):
            node_id = str(spec["id"])
            exists = bool(sdk._get_entity(node_id))
            if not exists and hasattr(sdk, "_lookup_nodes_in_record"):
                exists = bool(sdk._lookup_nodes_in_record(
                    [node_id],
                    labels=("Point", "Subject", "Object", "Event")))
            if not exists:
                raise ValueError(
                    f"{pid} names an entity that does not exist: {node_id!r}. "
                    "A criterion/finding may name an EXISTING entity by id, "
                    "or be a text statement to mint")
            id_by_key[pid] = node_id
            say(f"  ✓ {pid} → {node_id} (existing entity)")
            continue
        if isinstance(spec, dict):
            text = str(spec.get("text") or spec.get("name") or "")
            cred = spec.get("credibility") or DEFAULT_CLAIM_CREDIBILITY
        else:
            text, cred = str(spec), DEFAULT_CLAIM_CREDIBILITY
        try:
            # dedup=True keeps the write idempotent by content hash (#6671).
            point = sdk._create_point(
                "statement", text, dedup=True, credibility=cred)
            id_by_key[pid] = point["id"]
            say(f"  ✓ {pid} → {point['id']} (statement, credibility {cred})")
        except Exception as e:
            say(f"  ⚠ {pid}: {e}")

    return id_by_key, option_ids, statuses


#: The ONE predicate that records a decision's menu — `(entity)-[:consideredIn]->
#: (decision event)`. Registered in `projection.edges._VALID_EDGE_PREDICATES`
#: and `RECORD_CARRIED_STRUCTURAL_RELS` (S4), so a menu edge is journaled as a
#: `DirectEdgeCreated` and survives `rebuild_all`. ⛔ NOT `participatesIn` — that
#: is `Subject -> Event`, means `schema:attendee`, and the event write path mints
#: it automatically from the participant list (ONTOLOGY §3.6/:203).
PARTICIPATION_PREDICATE = "consideredIn"
#: The SELECTION predicate (#15195) — `(entity)-[:selectedIn]->(:Event)`. The
#: counterpart of the menu, pointing the same way, so the pair reads
#: symmetrically: the menu says what was weighed, this says what was chosen.
SELECTION_PREDICATE = "selectedIn"

#: The design's three role words (`docs/plans/2026-12-03-decision-process-and-
#: options.md` §3) — DERIVED from the menu and selection edges, never stored.
NOT_WEIGHED = "considered"
SELECTED = "selected"
PASSED_OVER = "rejected"


def participation_roles(sdk, decision_id: str) -> dict:
    """Each option's role IN THIS DECISION — **derived, never stored** (#15147 S4).

    ``{"roles": {entity_id: "considered" | "selected" | "rejected"},
       "selected": [entity_id, ...], "selected_not_in_menu": [entity_id, ...]}``

    ⛔ **THE SELECTION IS EDGES, NOT A FIELD (#15195).** A decision's menu is its
    ``consideredIn`` edges and its selection is its ``selectedIn`` edges — one per
    selected option, so a decision that chose three and a decision that chose
    nothing are both ordinary records, with no sentinel for "chose nothing" and
    no single-valued slot that could only hold one. This replaced the ``outcome``
    property, which conflated three facts (concluded?, which option?, none?) in
    one string.

    WHY THERE IS NO ROLE ON THE EDGE, and this is not a shortcut. `#15147`'s S4
    originally specified the role as an attribute of the participation edge.
    That is not expressible at this head: `Projection.create_edge` takes no
    property parameter (boundary-pinned by `tests/test_references_boundary_5213.py`)
    and `sdk._record_structural_edge` declines to journal properties (§9.6), so a
    role so written would be lost by the next `rebuild_all`. The resolution is
    that **the role needs no carrier at all** — it is a function of two facts
    already recorded:

      * which entities are in the menu — the ``consideredIn`` edges;
      * which of them were chosen — the ``selectedIn`` edges.

    A stored role would be a CACHE of this derivation, and all a cache can do is
    disagree with its inputs. PROV-O §3.3 states the same preference from the
    other side: *"Because the qualification form is more verbose, the unqualified
    form should be favored in cases where additional properties are not
    provided."* Here the additional property is not provided, and is not needed.

    THE DERIVATION, and why it has three values rather than two. The design's
    §3 table defines three words — *considered* (weighed in this decision, no
    verdict here), *selected* (an option this decision chose), *rejected*
    (weighed and passed over) — and it is the PRESENCE OF A SELECTION EDGE that
    decides between them, gated by whether the decision has ended:

      | selection edge | ended? | role |
      |---|---|---|
      | present | either | ``selected`` |
      | absent | no — open, or not opened | ``considered`` |
      | absent | yes — concluded or called off | ``rejected`` |

    \u26d4 MULTI-SELECTION IS ORDINARY: several ``selectedIn`` edges mean several
    chosen, which is what a pool is. There is no single-selection special case
    and no sentinel for "chose nothing" \u2014 that is simply zero selection edges
    on an ended decision.

    ⛔ A TWO-WAY ``rejected = in the menu and not the selection`` would make
    ``considered`` unreachable, so it would silently assert that an OPEN decision
    had already passed over every option it is still weighing. That is the one
    thing *"live never implies selected here"* forbids, one direction over.

    ⛔ REJECTION IS DECISION-SCOPED AND NEVER WRITTEN ANYWHERE — no global
    "rejected" flag, and nothing is deprecated on loss (design §3). This read is
    the only place the word exists.

    A ``selectedIn`` edge to an entity with no ``consideredIn`` edge is an
    INCOMPLETE record, not a fourth role. It is reported as
    ``selected_not_in_menu`` so a caller can tell "nothing was selected" from
    "the menu and the selection disagree" instead of reading the same ``{}`` for
    both. The ``selectedIn`` write door prevents the shape (a selection writes
    the menu edge when it is missing), so a record in this state was written some
    other way or before that rule.
    """
    proj = sdk._get_proj()
    # The menu, the selection and the decision's own end state in ONE read, so
    # the decision node is the one the edges actually point at — never a
    # same-`id` neighbour reached by a second guess (two Events can share a
    # candidate `id`; `eventId` is the identity).
    rows = proj.g.ro_query(
        f"MATCH (o)-[:{PARTICIPATION_PREDICATE}]->(d:Event) "
        "WHERE d.id = $did OR d.eventId = $did "
        "OPTIONAL MATCH (s)-[sel:" + SELECTION_PREDICATE + "]->(d) "
        "RETURN coalesce(o.id, o.name), coalesce(s.id, s.name), d.endedAt "
        "LIMIT 10000",
        params={"did": decision_id},
    ).result_set
    members: list[str] = []
    selected_in_menu: set[str] = set()
    ended = False
    for member_id, selected_id, ended_at in rows:
        if isinstance(member_id, str) and member_id and member_id not in members:
            members.append(member_id)
        if isinstance(selected_id, str) and selected_id:
            selected_in_menu.add(selected_id)
        if ended_at:
            ended = True
    # The selections THEMSELVES, whether or not the option is in the menu: a
    # selection outside the menu is an INCOMPLETE record and must be reported,
    # not silently folded into the menu.
    sel_rows = proj.g.ro_query(
        f"MATCH (s)-[:{SELECTION_PREDICATE}]->(d:Event) "
        "WHERE d.id = $did OR d.eventId = $did "
        "RETURN coalesce(s.id, s.name) LIMIT 10000",
        params={"did": decision_id},
    ).result_set
    selected = [r[0] for r in sel_rows if isinstance(r[0], str) and r[0]]
    # #16404: record-first decision writes (CacheFoldDenial) or evicted cache
    # nodes live only in the truth store. Merge its participation facts with the
    # cache answer; the cache stays the first source, the truth store fills any
    # gap. ``ro_query`` above is unchanged (the #15147 read-only invariant).
    _record_facts = None
    _truth_reader = getattr(sdk, "_truth_store_participation", None)
    if callable(_truth_reader):
        _record_facts = _truth_reader(decision_id)
    if isinstance(_record_facts, dict):
        for _member in _record_facts.get("members") or ():
            if (isinstance(_member, str) and _member
                    and _member not in members):
                members.append(_member)
        for _sel in _record_facts.get("selected") or ():
            if isinstance(_sel, str) and _sel and _sel not in selected:
                selected.append(_sel)
        if _record_facts.get("ended"):
            ended = True
    selected_set = set(selected)
    # ⛔ THE ROLE IS A FUNCTION OF TWO FACTS, both of which are edges: whether the
    # option is in the MENU and whether it carries a SELECTION edge. The
    # decision's end state decides only whether an unselected option has been
    # passed over (`rejected`) or is still under consideration (`considered`).
    roles: dict[str, str] = {}
    for member_id in members:
        if member_id in selected_set:
            roles[member_id] = SELECTED
        elif ended:
            roles[member_id] = PASSED_OVER
        else:
            roles[member_id] = NOT_WEIGHED
    return {
        "roles": roles,
        "selected": selected,
        "selected_not_in_menu": sorted(selected_set - set(members)),
    }


def find_operators(proj, op_type: str, source_id: str, target_id: str,
                   label: str | None, *,
                   any_label: bool = False) -> list[dict]:
    """Existing operators on this bridge, as dicts with the facts EP needs.

    Each row is ``{"id", "status", "outdated", "label", "direction",
    "targets", "isClosed", "pipelineSlot"}``.

    Returns ALL matches, not just the first: a graph already polluted by an
    earlier run has duplicate copies of every edge, and a relevance edge must
    damp every copy it finds — damping one leaves the other at full weight,
    which is the asymmetry #6671 measured.

    ``any_label=True`` drops the label arm of the identity (used to ask "what
    sits on this triple at all?", which the relevance arm needs before deciding
    what it may damp).

    ``status``, the legacy ``outdated`` flag and the Layer-3 ``label`` come back
    because the caller must know three things it cannot assume: whether EP reads
    the bridge (`tortoise.live._live_only` = not draft AND not
    terminal(status, outdated)), which claim it is (two labels over one triple
    are two claims), and whether the operator IS this bridge (``targets`` > 1
    means it also claims other pairs, so reusing it would widen this decision).
    A status-less operator reads as `live`, the graph's own default.
    """
    label_arm = "" if any_label else \
        "AND coalesce(op.label, '') = coalesce($label, '') "
    rows = proj.g.ro_query(
        # Label-free endpoints: the write door admits :Point/:Subject/:Object/
        # :Event endpoints (#7902), so a `:Point` anchor would miss a
        # Subject/Object endpoint and duplicate the edge. The op node keeps
        # `:Point` (an operator IS a Point, is_operator:true).
        "MATCH (s {id:$sid})-[ri:INPUT]->(op:Point {is_operator:true})"
        "-[ro]->(t {id:$tid}) "
        "WHERE op.op_type = $op AND ri.idx = 0 AND ro.idx > 0 "
        + label_arm +
        "RETURN op.id, op.status, coalesce(op.outdated, false), "
        "coalesce(op.label, ''), coalesce(op.direction, ''), "
        # #14796: the POSITION axis rides the SAME row, so `is_ranked` /
        # `status_note` ask EP's own two-axis rule without a second read.
        "coalesce(op.isClosed, false), op.pipelineSlot",
        params={"sid": source_id, "tid": target_id, "op": op_type,
                "label": label},
    ).result_set
    if not rows:
        return []
    # ONE pattern, no re-bind: filtering `op` and then matching `op` again in a
    # following clause is the #6976 shape — on the canonical 6.0.1 instance the
    # predicate is dropped and the count reads OTHER points' edges
    # (`tests/test_relationships_bounded.py`). `r.idx > 0` is null for the
    # mitigation's `mitigated_by` edges, so those cannot inflate the count.
    counts = dict(proj.g.ro_query(
        "MATCH (op:Point)-[r]->() "
        "WHERE op.id IN $ids AND r.idx > 0 RETURN op.id, count(r)",
        params={"ids": [row[0] for row in rows]},
    ).result_set)
    return [{"id": row[0], "status": row[1] or "live",
             "outdated": bool(row[2]), "label": row[3] or "",
             "direction": row[4] or "",
             # #14796: the position markers, so this row answers both axes.
             "isClosed": bool(row[5]) if len(row) > 5 else False,
             "pipelineSlot": row[6] if len(row) > 6 else None,
             "targets": int(counts.get(row[0], 0))} for row in rows]


def single_pair(rows: list[dict]) -> list[dict]:
    """The rows that ARE a single-pair bridge (``targets == 1``).

    The predicate that decides reuse, dampability and mint licensing, stated
    once: `targets > 1` means the operator also claims other pairs, so it is not
    "this" bridge. Four hand-written ``row["targets"] == 1`` filters is how the
    two arms drifted apart before #9631.
    """
    return [row for row in rows if row["targets"] == 1]


def shared_bridges(rows: list[dict]) -> list[dict]:
    """The rows that are NOT a single-pair bridge (they claim other pairs)."""
    return [row for row in rows if row["targets"] != 1]


def is_ranked(row: dict) -> bool:
    """EP's own rule (`tortoise.live._live_only`): not draft, not terminal.

    ⛔ BOTH AXES (#14796). `_live_only` is a CYPHER predicate that has always
    read the position axis (`isClosed`, or a stage in the resolved `terminal`
    slot) beside the lifecycle word; this mirror read only the word, so a bridge
    the graph records as ended — closed on the position axis, status still
    `live` — was reported as RANKED, and `status_note` then declined to say why
    it was excluded, because neither of its branches fired. The two inputs ride
    the SAME `find_operators` row (`coalesce(op.isClosed, false)` /
    `op.pipelineSlot`), so no caller does a second read; `.get()` because a
    caller that builds a row by hand (a test double) reads as "no position",
    which is the same answer as an unstored marker.
    """
    from tortoise.live import is_draft_status, is_terminal_status

    return (not is_draft_status(row["status"])
            and not is_terminal_status(row["status"], row["outdated"],
                                       is_closed=row.get("isClosed"),
                                       stage_slot=row.get("pipelineSlot")))


def status_note(row: dict) -> str | None:
    """A TRUE one-line note about why this bridge is (or is not) ranked."""
    from tortoise.live import is_draft_status, is_terminal_status

    if row["outdated"]:
        # `outdated=true` is server-managed (`invalidate_point`), and
        # `update_point` refuses to clear it — so no promotion remedy is
        # offered here, whatever the status says (#6699/#2422).
        return (f"elected operator {row['id']}, outdated=true "
                f"(status={row['status']}) — the legacy dead marker; EP "
                "excludes it and update_point cannot clear it, so this bridge "
                "stays out of the ranking; it is NOT duplicated (#6671)")
    if is_draft_status(row["status"]):
        return (f"elected operator {row['id']}, status=draft — EP excludes "
                "draft operators (#780), so this bridge does not participate in "
                "the ranking until it is promoted "
                "(update_point(id, status='live')); it is NOT duplicated "
                "(#6671)")
    if is_terminal_status(row["status"], row["outdated"],
                          is_closed=row.get("isClosed"),
                          stage_slot=row.get("pipelineSlot")):
        # #14796: `_live_only` reads BOTH axes, so this branch is now reached by
        # a bridge ended only on the POSITION axis — whose status is still
        # `live`. Saying "a TERMINAL status" about that row would be false, so
        # the note names the axis that actually excluded it, from the ONE
        # declaration (`live.ending_axes`). The word-axis wording is unchanged,
        # because it is a contract the decide surface already states
        # (`tests/test_decide.py` pins `TERMINAL` + `status=<word>` on it).
        from tortoise.live import TERMINAL_STAGE_SLOT, ending_axes

        axes = ending_axes(row["status"], row["outdated"],
                           is_closed=row.get("isClosed"),
                           stage_slot=row.get("pipelineSlot"))
        if not ({"status", "outdated"} & set(axes)):
            markers = ", ".join(
                "isClosed=true" if m == "isClosed"
                else f"pipelineSlot={TERMINAL_STAGE_SLOT!r}"
                for m in axes)
            return (f"elected operator {row['id']}, {markers} "
                    f"(status={row['status']}) — an ENDED record on the "
                    "POSITION axis (#13034's second source, #14796); EP "
                    "excludes it and the lifecycle doors cannot resurrect "
                    "it, so this bridge stays out of the ranking; it is NOT "
                    "duplicated (#6671)")
        return (f"elected operator {row['id']}, status={row['status']} — a "
                "TERMINAL status; EP excludes it (#2422) and update_point "
                "cannot resurrect it, so this bridge stays out of the ranking; "
                "it is NOT duplicated (#6671)")
    return None


def direction_note(row: dict, requested: str | None) -> str | None:
    """Say it out loud when a declared direction is not the stored one.

    Storing is VERBATIM and an existing bridge keeps its direction, so
    re-running a decision with a different ``--direction`` cannot change it —
    the alternative (filing a second operator) is the irreversible duplication
    this module exists to prevent. A silent mismatch would be worse than either.

    An EMPTY stored direction is its own case, not a non-case: operators written
    before #7852 carry no ``direction`` property at all, so on any older graph
    the requested direction is dropped for the most common shape there is.
    """
    if requested is None:
        return None
    from tortoise.live import canonical_direction, direction_spellings

    stored = row.get("direction")
    if not stored:
        return (f"elected operator {row['id']} records NO direction — the "
                f"requested {requested!r} is NOT applied in place (a second "
                "operator would duplicate the bridge, #6671)")
    stored_canon = canonical_direction(stored)
    if stored_canon is not None and stored_canon in direction_spellings(requested):
        return None
    return (f"elected operator {row['id']} keeps its stored direction "
            f"{stored!r} — the requested {requested!r} is NOT applied "
            "in place (a second operator would duplicate the bridge, #6671)")


def resolve_or_create_operator(sdk, proj, op_type: str, source_id: str,
                               target_id: str, label: str | None,
                               cache: dict[tuple[str, str, str, str], str],
                               *, any_label: bool = False,
                               create_kwargs: dict | None = None,
                               admit_node=None,
                               ) -> tuple[str, bool, str | None]:
    """Write the edge idempotently — ONE operator per single-pair bridge.

    Returns ``(operator_id, reused, note)``; ``note`` is a warning to print.

    Idempotence is by the graph's own operator identity, and it is bounded by
    TWO facts read from the graph, not assumed:

    * a copy EP does not read (draft / terminal status / legacy
      ``outdated=true``) is never preferred over one it does — and it is never
      "fixed" by filing a live twin, which is the decision recorded on #6671's
      scoping ("Creating a second operator instead would reintroduce the exact
      duplication this issue is about"). A twin is not cosmetic:
      ``update_point(draft_id, status="live")`` is a legitimate call, and after
      a twin exists it leaves TWO live operators on one bridge (measured), which
      EP reads twice — with no edge-delete API.
    * an operator with ``targets > 1`` is NOT this bridge: it also claims other
      pairs, so reusing it would silently widen the decision's claim (and a
      relevance edge on the pair would damp the other pairs through it). A
      single-pair bridge is written instead, which the next run then reuses.

    ``create_kwargs`` are forwarded to ``create_operator`` on the CREATE branch
    only (the CLI's ``--direction``, #7813) — they take no part in the identity,
    so a re-run reuses the bridge it filed and ``direction_note`` says so.
    """
    key = (source_id, op_type, target_id, "" if any_label else (label or ""))
    if key in cache:
        return cache[key], True, None
    if admit_node is not None:
        all_on_triple = find_operators(
            proj, op_type, source_id, target_id, None, any_label=True
        )
        if any(not admit_node(row.get("id")) for row in all_on_triple):
            return None, True, "operator not accessible"
    matches = find_operators(proj, op_type, source_id, target_id, label,
                             any_label=any_label)
    single = single_pair(matches)
    if single:
        # Prefer the copy EP reads (live and propagating); on a polluted bridge
        # with identical copies, storage order is arbitrary.
        from tortoise.live import direction_flows

        ranked = [row for row in single if is_ranked(row)]
        flowing = [row for row in ranked if any(direction_flows(row.get("direction")))]
        elected = (flowing or ranked or single)[0]
        cache[key] = elected["id"]
        # BOTH facts, not whichever comes first: a draft bridge whose declared
        # direction was not applied is exactly the one a reader will promote
        # later, so it is the last place to drop half the warning.
        notes = [n for n in (
            status_note(elected),
            direction_note(elected, (create_kwargs or {}).get("direction")),
        ) if n]
        return elected["id"], True, (" ".join(notes) or None)
    note = None
    if matches:
        multi = ", ".join(f"{row['id']} ({row['targets']} targets)"
                          for row in matches)
        note = (f"existing operator(s) {multi} on this triple also claim other "
                "pairs — not reused (it would widen this decision's claim); a "
                "single-pair bridge is created")
    else:
        # The label is part of the identity, so the write does not reuse a
        # bridge filed under a DIFFERENT label — two predicates over one triple
        # are two claims — and the mirror reading is the same asymmetry: an
        # UNLABELLED write does not reuse a labelled bridge. Either way a second
        # claim is created, so say what is already there instead of filing an
        # unreported twin on the first post-upgrade run of an existing decision
        # file.
        others = [row for row in find_operators(
            proj, op_type, source_id, target_id, label, any_label=True)
            if row["label"] != (label or "")
            and (admit_node is None or admit_node(row.get("id")))]
        if others:
            named = ", ".join(
                f'{row["id"]} ({row["label"] or "unlabelled"})'
                for row in others)
            if label:
                note = (f"existing operator(s) {named} on this triple carry a "
                        "DIFFERENT label — not reused (the label is part of "
                        "the operator identity, so this is a second claim); "
                        "a labelled bridge is created")
            else:
                note = (f"existing operator(s) {named} on this triple carry a "
                        "LABEL — not reused (the label is part of the operator "
                        "identity, so this is a second claim); an UNLABELLED "
                        "bridge is created")
    op = sdk._create_operator(op_type, source_id, [target_id], label=label,
                             **(create_kwargs or {}))
    mismatch_warnings = [
        str(w.get("message") or w.get("code"))
        for w in (op.get("warnings") or ())
        if isinstance(w, dict) and w.get("code") == "mechanism_mismatch"
    ]
    if mismatch_warnings:
        mismatch_note = " ".join(mismatch_warnings)
        note = f"{note} {mismatch_note}" if note else mismatch_note
    cache[key] = op["id"]
    return op["id"], False, note


def select_damp_targets(proj, op_type: str, source_id: str, target_id: str,
                        label: str | None) -> dict:
    """Which operators a relevance edge may damp — the ONE relevance-arm rule.

    A relevance edge is a MITIGATION, not a claim of its own, so this function
    never writes anything. It returns the FACTS; which of them licenses a mint is
    stated once, in ``may_mint_damped_bridge``::

        {"targets": [ids...],          # every dampable copy on the triple
         "notes": ["...", ...],        # why it declined / what it scoped
         "singles": [ids...],          # single-pair bridges in the LABEL SCOPE
         "other_labels": [ids...],     # bridges under ANY OTHER label
         "bridges": int}               # how many bridges sit on the triple

    The NOTES describe the bridges that are ALREADY there; they never state what
    the caller will do next, because the two callers differ exactly there (the
    script refuses to mint, the CLI wires a bridge to damp). A shared note that
    said "nothing damped" would be printed by a caller that then damped a fresh
    bridge — the drift this module exists to end, in user-facing prose.

    ``label`` scopes the dampening when the caller names one (two labels over
    one triple are two claims — damping a `refutes` bridge on behalf of a
    `supports` mitigation would silently weaken a claim the caller did not
    name). Without a label the edge damps the unlabelled bridge when there is
    one, and refuses to guess when the triple carries several distinct labels.
    """
    # ONE query, then scope it in Python: `bridges` must mean "how many bridges
    # sit on the triple" (that is what the docstring promises and what the mint
    # gate needs), and a label-scoped lookup alone cannot answer it. A labelled
    # edge on a triple that carries other labels is NOT an empty triple.
    on_triple = find_operators(proj, op_type, source_id, target_id, None,
                               any_label=True)
    if label is None:
        found, other_labels, other_rows = on_triple, [], []
    else:
        found = [row for row in on_triple if row["label"] == label]
        other_rows = [row for row in on_triple if row["label"] != label]
        # EVERY other-label bridge, shared or not: the gate refuses to mint next
        # to a claim under another label whether or not that claim is
        # single-pair, so counting only single-pair ones made two states that
        # differ solely in the other bridge's target count behave oppositely
        # (#9631 review, round 5).
        other_labels = [row["id"] for row in other_rows]
    bridges = len(on_triple)

    if not found:
        named = f"{label} " if label else ""
        notes = [f"no {named}bridge on this triple"]
        if other_rows:
            present = ", ".join(
                f'{row["id"]} ({row["label"] or "unlabelled"})'
                for row in other_rows)
            notes.append(
                f"the triple carries {present} under a DIFFERENT label — not "
                "damped (a relevance edge damps only the claim it names)")
        return {"targets": [], "bridges": bridges, "singles": [],
                "other_labels": other_labels, "notes": notes}
    notes: list[str] = []
    # #6671 review: a bridge with ``targets > 1`` also claims OTHER pairs, so
    # damping it here would weaken claims this edge never named — the exact
    # hazard ``resolve_or_create_operator`` refuses to create. The two arms
    # must state ONE rule, so the exclusion is applied here too instead of
    # being asserted only in the ``edges`` arm's prose.
    shared = shared_bridges(found)
    if shared:
        named = ", ".join(f'{row["id"]} ({row["targets"]} targets)'
                          for row in shared)
        notes.append(f"{named} also claim other pairs — not damped (it would "
                     "weaken claims this edge did not name)")
    single = single_pair(found)
    if not single:
        scope = f"under {label!r} " if label else ""
        notes.append(f"no single-pair bridge {scope}on this triple — every "
                     "bridge in scope is shared with other pairs")
        # `other_labels` still matters HERE: a bridge under a different label is
        # a claim this edge did not name, so the mint gate must refuse even
        # though the named scope has nothing to damp.
        return {"targets": [], "bridges": bridges, "singles": [],
                "other_labels": other_labels, "notes": notes}
    found = single
    if label is not None:
        targets = [row["id"] for row in found]
    elif any(row["label"] == "" for row in found):
        targets = [row["id"] for row in found if row["label"] == ""]
    elif len({row["label"] for row in found}) == 1:
        targets = [row["id"] for row in found]
    else:
        labels = sorted({row["label"] for row in found})
        notes.append(f"this triple carries {len(labels)} distinct labels "
                     f"{labels} and the edge names none — nothing damped")
        targets = []
    return {"targets": targets, "bridges": bridges,
            "singles": [row["id"] for row in found],
            "other_labels": other_labels, "notes": notes}


def may_mint_damped_bridge(pick: dict) -> bool:
    """May the caller WRITE an operator for a relevance edge it cannot damp?

    The `tortoise decide` CLI documents minting the operator a relevance edge
    damps; `graph-scripts/decide.py` refuses ("a relevance edge never mints a
    claim"). That is the only difference between them, and it is stated HERE so
    the two entry points cannot drift into different answers:

    * no single-pair bridge in the label scope, and NOTHING on the triple under
      another label → mint. Either the triple is empty, or every bridge on it is
      shared with other pairs — the same state `resolve_or_create_operator`
      writes a single-pair bridge out of for the `edges` arm. Minting here is
      that rule, not a twin.
    * a single-pair bridge exists in scope → NEVER mint: that is the twin, and
      the relevance edge had something to damp (including the ambiguous
      several-labels case, which refuses rather than guesses).
    * the triple carries a bridge under a DIFFERENT label (`other_labels`, shared
      or single-pair) → NEVER mint: the caller named a claim that does not
      exist as such, and filing a parallel one would add a claim the input never
      declared. The bridge's target count must not change the answer, which is
      why this reads every other-label bridge and not just the single-pair ones.
    """
    return not pick["singles"] and not pick["other_labels"]


def damped_factor_ids(targets: list[str]) -> list[str]:
    """The operators a relevance edge damped, for an explicit factor list.

    EVERY damped copy belongs in the list, not just the first: a polluted triple
    (duplicates of one bridge) has all its copies damped, and leaving one out
    makes the factor list disagree with the graph — and with the OTHER entry
    point, which is the drift this module exists to prevent. Deduped, because a
    factor list must not carry the same operator twice: EP would count one
    bridge as two.

    Takes the ids the caller actually damped (``pick["targets"]``, or the freshly
    minted bridge), never a dict: an earlier version spread the dict beside an
    explicit ``targets`` key, and the spread silently won.
    """
    seen: list[str] = []
    for op_id in targets:
        if op_id not in seen:
            seen.append(op_id)
    return seen


# ═══════════════════════════════════════════════════════════════════════════
# Wave 3B.3 — Decision selection & Decision → Work promotion (ONE writer)
#
# Both the HTTP UI (`POST /decisions/{id}/promote-option`) and the SDK
# `record_decision(decision_id=..., selected_option_id=..., promote_to_work=...)`
# call the helpers below. The decision's selection is always the `selectedIn`
# edge from the CHOSEN OPTION to the decision Event; the Work handoff is a
# durable semantic edge (`produces` decision → WorkItem, and `realises`
# WorkItem → chosen option when the WorkItem is a distinct entity), never the
# EP-inert `related` association.
# ═══════════════════════════════════════════════════════════════════════════

WORK_REALISES_PREDICATE = "realises"
WORK_PRODUCES_PREDICATE = "produces"


class DecisionPromotionConflict(ValueError):
    """A promoted Initiative/WorkItem name collides with an existing Object."""


def _link_with_visibility(sdk, visibility, *args, **kwargs):
    if visibility is None:
        return sdk.link_entities(*args, **kwargs)
    from . import decision_readings

    with decision_readings.visibility_scope(visibility):
        return sdk.link_entities(*args, **kwargs)


def _node_labels_props(sdk, node_id: str) -> tuple[list[str], dict]:
    proj = sdk._get_proj()
    rows = proj.g.ro_query(
        "MATCH (n) WHERE coalesce(n.id, n.eventId) = $id "
        "RETURN labels(n), properties(n) LIMIT 1",
        params={"id": node_id},
    ).result_set
    if rows:
        return list(rows[0][0] or []), dict(rows[0][1] or {})
    lookup = getattr(sdk, "_lookup_nodes_in_record", None)
    if callable(lookup):
        hit = lookup(
            [node_id], labels=("Point", "Subject", "Object", "Event")
        ).get(node_id)
        if hit is not None:
            return [hit[0]], dict(hit[1] or {})
    return [], {}


def _validate_decision_option(sdk, decision_id: str, option_id: str):
    from . import decision_lifecycle, live

    d_labels, d_props = _node_labels_props(sdk, decision_id)
    if not d_labels or "Event" not in d_labels:
        raise ValueError(f"Decision {decision_id!r} is not an Event")
    if not decision_lifecycle.names_a_decision(d_props.get("eventKind")):
        raise ValueError(f"Entity {decision_id!r} is not a decision event")
    if d_props.get("eventKind") != "decision":
        raise ValueError(
            f"Decision {decision_id!r} has eventKind {d_props.get('eventKind')!r}; "
            "selection requires the literal kind 'decision'"
        )
    if live.is_terminal_status(
        d_props.get("status"),
        bool(d_props.get("outdated")),
        is_closed=d_props.get("isClosed"),
        stage_slot=d_props.get("pipelineSlot"),
    ):
        raise ValueError(
            f"Decision {decision_id!r} is ended (status={d_props.get('status')!r}) "
            "— it was called off or replaced"
        )

    proj = sdk._get_proj()
    menu = proj.g.ro_query(
        "MATCH (o)-[:consideredIn]->(d:Event) "
        "WHERE coalesce(o.id, o.eventId) = $oid "
        "AND (d.id = $did OR d.eventId = $did) RETURN 1 LIMIT 1",
        params={"oid": option_id, "did": decision_id},
    ).result_set
    if not menu:
        has_record = getattr(sdk, "_has_edge_in_record", None)
        if not (
            callable(has_record)
            and has_record(option_id, decision_id, "consideredIn")
        ):
            raise ValueError(
                f"Option {option_id!r} is not in the consideredIn menu of "
                f"decision {decision_id!r}"
            )

    o_labels, o_props = _node_labels_props(sdk, option_id)
    if not o_labels:
        raise ValueError(f"Option {option_id!r} does not exist")
    return decision_id, o_labels, o_props


def select_decision_option(sdk, decision_id: str, option_id: str, *,
                           visibility=None, promote_draft: bool = True) -> dict:
    """Record a decision's selection (`option -[:selectedIn]-> decision`).

    Selection is the trigger at close: a draft Object option is promoted to
    `live`. The decision Event's own lifecycle is stamped by the `selectedIn`
    write door (it sets `endedAt`/`status=live`), so no second lifecycle writer
    exists here.
    """
    decision_id, o_labels, o_props = _validate_decision_option(
        sdk, decision_id, option_id
    )
    should_promote = (
        promote_draft
        and "Object" in o_labels
        and o_props.get("status") == "draft"
    )
    g = sdk._get_proj().g
    selection_preexisting = _edge_direction(
        g, SELECTION_PREDICATE, option_id, decision_id
    ) is not None
    # Write the selection FIRST: a failed link must not leave an unselected
    # option promoted draft -> live.
    res = _link_with_visibility(
        sdk, visibility, SELECTION_PREDICATE, option_id, decision_id
    )
    if should_promote:
        try:
            sdk.update_knowledge(option_id, status="live")
        except Exception:
            if not selection_preexisting:
                try:
                    _delete_labelled_edge(
                        sdk, SELECTION_PREDICATE, option_id, decision_id
                    )
                except Exception:
                    import logging

                    logging.getLogger(__name__).warning(
                        "failed to roll back selectedIn %s->%s",
                        option_id, decision_id,
                    )
            raise
    return {
        "decision_id": decision_id,
        "option_id": option_id,
        "selection_result": res,
    }


def _edge_direction(g, label: str, a_id: str, b_id: str) -> str | None:
    rows = g.ro_query(
        "MATCH (a)-[r]->(b) "
        "WHERE (type(r) = $label OR (type(r) = 'IMPL' AND r.label = $label)) "
        "AND coalesce(a.id, a.eventId, a.url) = $a "
        "AND coalesce(b.id, b.eventId, b.url) = $b "
        "RETURN coalesce(r.direction, '->') LIMIT 1",
        params={"label": label, "a": a_id, "b": b_id},
    ).result_set
    if rows and rows[0] and rows[0][0]:
        return str(rows[0][0])
    return None


def _delete_labelled_edge(sdk, label: str, a_id: str, b_id: str) -> None:
    from .projection import _cache_write_authorized
    from .projection_eviction import _graph_query

    g = sdk._get_proj().g
    with _cache_write_authorized("decide-wiring.rollback"):
        _graph_query(
            g,
            "MATCH (a)-[r]->(b) "
            "WHERE (type(r) = $label OR (type(r) = 'IMPL' AND r.label = $label)) "
            "AND coalesce(a.id, a.eventId, a.url) = $a "
            "AND coalesce(b.id, b.eventId, b.url) = $b "
            "DELETE r",
            params={"label": label, "a": a_id, "b": b_id},
        )


def _create_promoted_object(sdk, name: str, *, kind: str, visibility) -> str:
    from .entity_identity import _live_holders_same_entity
    from .sense_making import _admit_node

    g = sdk._get_proj().g
    holders, _name_props = _live_holders_same_entity(g, "Object", name)
    if holders:
        existing = next((str(h) for h in holders if h), None)
        if existing and _admit_node(visibility, existing):
            detail = (
                f"Initiative {name!r} already exists as {existing!r}; "
                "pass its id instead of creating a new one."
            )
        else:
            detail = f"Initiative {name!r} could not be created; choose another name."
        raise DecisionPromotionConflict(detail)
    result = sdk.create_entity("object", name, objectKind=kind)
    node_id = str((result.get("node") or {}).get("id") or "")
    if not node_id:
        raise ValueError("Object creation returned no id")
    identity = result.get("identity") or {}
    outcome = identity.get("outcome")
    if outcome is not None and outcome != "minted":
        if _admit_node(visibility, node_id):
            detail = f"Initiative {name!r} resolved to an existing entity {node_id!r}."
        else:
            detail = f"Initiative {name!r} could not be created; choose another name."
        raise DecisionPromotionConflict(detail)
    return node_id


def promote_decision_option(sdk, decision_id: str, option_id: str | None = None,
                            *, selected_option_id: str | None = None,
                            goal_id: str | None = None,
                            title: str | None = None,
                            work_title: str | None = None,
                            kind: str = "core:Project",
                            visibility=None) -> dict:
    """Select an option and promote it to Work — the shared Decision → Work handoff.

    Preserves the option's `selectedIn` provenance, promotes (or creates) the
    resulting Initiative/WorkItem Object, wires `addresses` to `goal_id` when
    given, and attaches a durable semantic handoff edge instead of the EP-inert
    `related` association: `produces` from the decision Event to the WorkItem,
    and `realises` from a newly-created WorkItem back to the chosen option.

    Rollback is part of the contract: a failure after mutating the option or
    writing the goal edge restores the option's fields, restores/removes the
    goal edge, and deletes a newly-created Initiative.
    """
    if option_id is None:
        option_id = selected_option_id
    if not option_id:
        raise ValueError(
            "promote_decision_option requires an option id "
            "(`option_id=` or `selected_option_id=`)"
        )
    if title is None and work_title is not None:
        title = work_title
    if title is not None:
        title = str(title)

    decision_id, o_labels, o_props = _validate_decision_option(
        sdk, decision_id, option_id
    )
    g = sdk._get_proj().g
    created_initiative_id: str | None = None
    created_nodes = 0
    original_status = o_props.get("status")
    original_name = o_props.get("name")
    touched_option = False
    goal_edge_touched = False
    goal_edge_prior_direction: str | None = None
    selection_edge_touched = False
    selection_edge_source: str | None = None
    initiative_id: str | None = None

    try:
        if "Object" in o_labels:
            initiative_id = option_id
            touched_option = True
            upd: dict = {"status": "live"}
            if title:
                upd["name"] = title.strip()
            sdk.update_knowledge(initiative_id, **upd)
            if goal_id:
                goal_edge_prior_direction = _edge_direction(
                    g, "addresses", initiative_id, goal_id
                )
                _link_with_visibility(
                    sdk, visibility, "addresses", initiative_id, goal_id,
                    direction="->"
                )
                goal_edge_touched = True
            selection_edge_source = initiative_id
            selection_preexisting = _edge_direction(
                g, SELECTION_PREDICATE, initiative_id, decision_id
            ) is not None
            link_res = _link_with_visibility(
                sdk, visibility, SELECTION_PREDICATE, initiative_id, decision_id
            )
            selection_edge_touched = not selection_preexisting
            _link_with_visibility(
                sdk, visibility, WORK_PRODUCES_PREDICATE,
                decision_id, initiative_id
            )
        else:
            init_title = str(
                title
                or o_props.get("content")
                or o_props.get("name")
                or "Initiative"
            ).strip()
            initiative_id = _create_promoted_object(
                sdk, init_title, kind=kind, visibility=visibility
            )
            created_initiative_id = initiative_id
            created_nodes = 1
            _link_with_visibility(
                sdk, visibility, WORK_REALISES_PREDICATE,
                initiative_id, option_id
            )
            if goal_id:
                goal_edge_prior_direction = _edge_direction(
                    g, "addresses", initiative_id, goal_id
                )
                _link_with_visibility(
                    sdk, visibility, "addresses", initiative_id, goal_id,
                    direction="->"
                )
                goal_edge_touched = True
            selection_edge_source = option_id
            selection_preexisting = _edge_direction(
                g, SELECTION_PREDICATE, option_id, decision_id
            ) is not None
            link_res = _link_with_visibility(
                sdk, visibility, SELECTION_PREDICATE, option_id, decision_id
            )
            selection_edge_touched = not selection_preexisting
            _link_with_visibility(
                sdk, visibility, WORK_PRODUCES_PREDICATE,
                decision_id, initiative_id
            )
    except Exception:
        if selection_edge_touched and selection_edge_source:
            try:
                _delete_labelled_edge(
                    sdk, SELECTION_PREDICATE, selection_edge_source,
                    decision_id,
                )
            except Exception:
                import logging

                logging.getLogger(__name__).warning(
                    "failed to roll back selectedIn %s->%s",
                    selection_edge_source, decision_id,
                )
        if goal_edge_touched and goal_id and initiative_id:
            try:
                if goal_edge_prior_direction is None:
                    _delete_labelled_edge(
                        sdk, "addresses", initiative_id, goal_id
                    )
                else:
                    _link_with_visibility(
                        sdk, visibility, "addresses", initiative_id, goal_id,
                        direction=goal_edge_prior_direction,
                    )
            except Exception:
                import logging

                logging.getLogger(__name__).warning(
                    "failed to restore addresses edge %s->%s",
                    initiative_id, goal_id,
                )
        if created_initiative_id:
            try:
                sdk.delete_knowledge(created_initiative_id)
            except Exception:
                import logging

                logging.getLogger(__name__).warning(
                    "failed to roll back initiative %s", created_initiative_id
                )
        elif touched_option:
            try:
                restore: dict = {"status": original_status}
                if title:
                    restore["name"] = original_name
                sdk.update_knowledge(option_id, **restore)
            except Exception:
                import logging

                logging.getLogger(__name__).warning(
                    "failed to restore option fields for %s", option_id
                )
        raise

    return {
        "decision_id": decision_id,
        "option_id": option_id,
        "initiative_id": initiative_id,
        "goal_id": goal_id,
        "selection_result": link_res,
        "created_nodes": created_nodes,
    }


# ═══════════════════════════════════════════════════════════════════════════
# #16869 — Track C1: Orthogonal `enforcement` level (`hard` / `soft`) on
# governance kinds + deterministic pre-ranking feasibility gate.
# ═══════════════════════════════════════════════════════════════════════════

#: Governance kinds that commonly carry ``enforcement: "hard" | "soft"``.
#: Any entity explicitly setting ``enforcement`` in its properties is also
#: honoured; omitting ``enforcement`` defaults to ``"soft"`` everywhere for
#: 100% backward compatibility.
GOVERNANCE_KINDS: frozenset[str] = frozenset({
    "rule",
    "core:rule",
    "standard",
    "core:standard",
    "agreement",
    "core:agreement",
    "requirement",
    "product-strategy:requirement",
})

ENFORCEMENT_LEVELS: frozenset[str] = frozenset({"hard", "soft"})
DEFAULT_ENFORCEMENT_LEVEL: str = "soft"
WAIVER_LABELS: frozenset[str] = frozenset({"approvedBy", "waivedBy"})


def normalize_enforcement(value, *, door: str = "write") -> str:
    """Validate and normalize an explicit ``enforcement`` value to ``'hard'`` or ``'soft'``."""
    if not isinstance(value, str):
        raise ValueError(
            f"{door}: enforcement must be 'hard' or 'soft', got {value!r}"
        )
    normalized = value.strip().lower()
    if normalized not in ENFORCEMENT_LEVELS:
        raise ValueError(
            f"{door}: enforcement must be 'hard' or 'soft', got {value!r}"
        )
    return normalized


def effective_enforcement(props: dict | None) -> str:
    """Return ``'hard'`` when *props* declares hard enforcement, else ``'soft'``."""
    if not isinstance(props, dict):
        return DEFAULT_ENFORCEMENT_LEVEL
    raw = props.get("enforcement")
    if isinstance(raw, str) and raw.strip().lower() == "hard":
        return "hard"
    return DEFAULT_ENFORCEMENT_LEVEL


def is_live_waiver_node(props: dict | None) -> bool:
    """Return True iff *props* represents a live (non-draft, non-terminal) node."""
    if not isinstance(props, dict):
        return False
    from .live import is_terminal_status

    status = props.get("status")
    if isinstance(status, str) and status.strip().lower() == "draft":
        return False
    return not is_terminal_status(
        status,
        bool(props.get("outdated")),
        is_closed=bool(props.get("isClosed")),
        stage_slot=props.get("pipelineSlot"),
    )


def is_live_constraint_node(props: dict | None) -> bool:
    """Return True iff *props* is a live node with ``enforcement == 'hard'``."""
    return effective_enforcement(props) == "hard" and is_live_waiver_node(props)


def constraint_display_kind(props: dict | None, label: str | None = None) -> str:
    """Return the most specific ontology kind string for a constraint node."""
    if isinstance(props, dict):
        for key in ("objectKind", "subjectKind", "eventKind", "pointKind"):
            val = props.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    if isinstance(label, str) and label.strip():
        return label.strip()
    return "entity"


def constraint_display_name(props: dict | None, fallback_id: str) -> str:
    """Return a concise human-readable label for a constraint node."""
    if isinstance(props, dict):
        for key in ("name", "content"):
            val = props.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return fallback_id


def _waived_targets_from_impl_operator(
    edges: list[tuple[str, int]],
    target_ids: set[str],
    nodes_by_id: dict[str, dict],
    labels_by_id: dict[str, str],
) -> set[str]:
    """Resolve waived target ids from one live ``approvedBy``/``waivedBy`` IMPL operator.

    ``create_operator("IMPL", source, targets, label="approvedBy")`` and
    ``_file_human_approval`` place the approval/waiver authority at ``idx == 0``
    and the approved/waived items at ``idx >= 1``.  When a target sits at
    ``idx >= 1``, ONLY the ``idx == 0`` source endpoint authorizes its waiver —
    sibling targets at ``idx >= 1`` never keep a waiver alive once the approval
    decision is deprecated.  If a caller placed a target at ``idx == 0``
    (reverse orientation), only a live approval/decision Event or Subject at
    ``idx >= 1`` qualifies.
    """
    src_ids = [tgt for tgt, idx in edges if idx == 0]
    tgt_ids = [tgt for tgt, idx in edges if idx > 0]
    waived: set[str] = set()

    def _is_live_non_op(nid: str) -> bool:
        node = nodes_by_id.get(nid)
        return (
            isinstance(node, dict)
            and not bool(node.get("is_operator"))
            and is_live_waiver_node(node)
        )

    def _is_live_approval_authority(nid: str) -> bool:
        if not _is_live_non_op(nid):
            return False
        node = nodes_by_id.get(nid) or {}
        if node.get("eventKind") in ("decision", "humanApproval"):
            return True
        return labels_by_id.get(nid) == "Subject"

    for t in tgt_ids:
        if t not in target_ids:
            continue
        if any(src != t and _is_live_non_op(src) for src in src_ids):
            waived.add(t)

    for t in src_ids:
        if t not in target_ids or t in waived:
            continue
        if any(other != t and _is_live_approval_authority(other) for other in tgt_ids):
            waived.add(t)

    return waived


def evaluate_hard_constraint_feasibility(
    sdk,
    proj,
    menu: list[str],
    *,
    admitted_fn,
    scenario_overlay: dict | None,
    record_source: tuple | None,
    resident_menu_lbl: dict[str, str],
    graph_nand_links: list[dict],
) -> dict[str, list[dict]]:
    """Deterministic pre-ranking feasibility gate (#16869).

    Inspects live hard constraints (``enforcement == "hard"``) contradicting
    any option in *menu* (via live ``NAND`` operator or direct ``NAND`` /
    ``refutes`` edge in either direction) and filters out violations that carry
    a live waiver (``waived=True`` on the constraint/operator, or a live
    ``approvedBy`` / ``waivedBy`` link from a live approval/decision node).

    Works identically across FalkorDB graph-served and Postgres/JSONL
    record-served paths without adding queries when no hard constraints fire.
    """
    if not menu:
        return {}

    menu_set = set(menu)
    # Each candidate: (option_id, constraint_id, op_id_or_None, relation,
    #                  constraint_props, constraint_label)
    candidates: list[tuple[str, str, str | None, str, dict, str | None]] = []

    if scenario_overlay is not None:
        ov_nodes = scenario_overlay.get("nodes") or {}
        ov_labels = scenario_overlay.get("labels") or {}

        for op_id, entry in (scenario_overlay.get("operators") or {}).items():
            if isinstance(op_id, str) and op_id.startswith("__draft_me_"):
                continue
            op_props = entry.get("props") or {}
            if op_props.get("op_type") != "NAND":
                continue
            if not is_live_waiver_node(op_props):
                continue
            if op_props.get("waived") is True:
                continue
            tgts = [
                e.get("tgt") for e in (entry.get("edges") or [])
                if isinstance(e.get("tgt"), str) and e.get("tgt")
            ]
            menu_tgts = [t for t in tgts if t in menu_set]
            if not menu_tgts:
                continue
            rel_label = op_props.get("label") or "NAND"
            for opt_id in menu_tgts:
                for other_id in tgts:
                    if other_id == opt_id:
                        continue
                    c_props = ov_nodes.get(other_id)
                    if not is_live_constraint_node(c_props):
                        continue
                    if not admitted_fn(other_id):
                        continue
                    if c_props.get("waived") is True:
                        continue
                    candidates.append((
                        opt_id,
                        other_id,
                        op_id,
                        str(rel_label),
                        c_props,
                        ov_labels.get(other_id),
                    ))

        for de in scenario_overlay.get("direct_edges") or []:
            if not isinstance(de, dict):
                continue
            rel = de.get("rel")
            if rel not in ("NAND", "refutes"):
                continue
            src, tgt = de.get("src"), de.get("tgt")
            if not isinstance(src, str) or not isinstance(tgt, str) or src == tgt:
                continue
            pairs = []
            if src in menu_set:
                pairs.append((src, tgt))
            if tgt in menu_set:
                pairs.append((tgt, src))
            rel_label = de.get("label") or rel or "NAND"
            for opt_id, other_id in pairs:
                c_props = ov_nodes.get(other_id)
                if not is_live_constraint_node(c_props):
                    continue
                if not admitted_fn(other_id):
                    continue
                if c_props.get("waived") is True:
                    continue
                candidates.append((
                    opt_id,
                    other_id,
                    None,
                    str(rel_label),
                    c_props,
                    ov_labels.get(other_id),
                ))
    else:
        for link in graph_nand_links:
            opt_id = link.get("option_id")
            cid = link.get("constraint_id")
            if not opt_id or not cid or opt_id == cid or opt_id not in menu_set:
                continue
            op_props = link.get("op_props")
            if op_props is not None:
                if not is_live_waiver_node(op_props):
                    continue
                if op_props.get("waived") is True:
                    continue
            c_props = link.get("constraint_props")
            if not is_live_constraint_node(c_props):
                continue
            if not admitted_fn(cid):
                continue
            if c_props.get("waived") is True:
                continue
            candidates.append((
                opt_id,
                cid,
                link.get("op_id"),
                str(link.get("relation") or "NAND"),
                c_props,
                link.get("constraint_label"),
            ))

    if not candidates:
        return {}

    # ── Waiver check (runs ONLY when >=1 candidate hard violation exists) ──
    waived_targets: set[str] = set()
    target_ids: set[str] = set()
    target_labels: dict[str, str] = {}
    for opt_id, cid, op_id, _rel, _cprops, clbl in candidates:
        target_ids.add(opt_id)
        target_ids.add(cid)
        if opt_id in resident_menu_lbl:
            target_labels[opt_id] = resident_menu_lbl[opt_id]
        if isinstance(clbl, str) and clbl:
            target_labels[cid] = clbl
        if isinstance(op_id, str) and op_id:
            target_ids.add(op_id)
            target_labels[op_id] = "Point"

    if scenario_overlay is not None:
        ov_nodes = scenario_overlay.get("nodes") or {}
        ov_labels = scenario_overlay.get("labels") or {}
        for tid in target_ids:
            if tid not in target_labels and tid in ov_labels:
                target_labels[tid] = ov_labels[tid]
        # 1. Operator-based waivers already hydrated in the overlay (0 queries).
        for _wop_id, entry in (scenario_overlay.get("operators") or {}).items():
            wprops = entry.get("props") or {}
            if wprops.get("op_type") != "IMPL":
                continue
            if wprops.get("label") not in WAIVER_LABELS:
                continue
            if not is_live_waiver_node(wprops):
                continue
            op_edges: list[tuple[str, int]] = []
            for e in (entry.get("edges") or []):
                tgt = e.get("tgt")
                if not isinstance(tgt, str) or not tgt:
                    continue
                try:
                    idx = int(e.get("idx") if e.get("idx") is not None else 1)
                except (TypeError, ValueError):
                    idx = 1
                op_edges.append((tgt, idx))
            waived_targets |= _waived_targets_from_impl_operator(
                op_edges, target_ids, ov_nodes, ov_labels,
            )

        # 2. Direct approvedBy/waivedBy edges (and any snapshot-only operator
        #    waivers not hydrated into the scenario overlay), reusing the active
        #    snapshot scope.
        remaining = sorted(target_ids - waived_targets)
        if remaining and record_source is not None:
            src_kind, src_scope = record_source
            if src_kind == "jsonl":
                snap = sdk._journal_truth_snapshot()
                snap_nodes = snap.get("nodes") or {}
                snap_labels = snap.get("labels") or {}
                snap_edges = snap.get("edges") or []
                op_edges_by_op: dict[str, list[tuple[str, int]]] = {}
                for edge in snap_edges:
                    if not isinstance(edge, dict):
                        continue
                    rel = edge.get("rel")
                    s, t = edge.get("src"), edge.get("tgt")
                    if not isinstance(s, str) or not isinstance(t, str) or s == t:
                        continue
                    s_node = snap_nodes.get(s)
                    t_node = snap_nodes.get(t)
                    if rel == "IMPL" and isinstance(s_node, dict) and bool(s_node.get("is_operator")):
                        try:
                            idx = int(edge.get("idx") if edge.get("idx") is not None else 1)
                        except (TypeError, ValueError):
                            idx = 1
                        op_edges_by_op.setdefault(s, []).append((t, idx))
                        continue
                    # Direct approvedBy/waivedBy edges (never match operator
                    # Point edges here; those are resolved via their approving
                    # source endpoint below). Missing nodes fail closed (None -> False).
                    if rel not in WAIVER_LABELS:
                        continue
                    if (
                        s in target_ids
                        and isinstance(t_node, dict)
                        and not bool(t_node.get("is_operator"))
                        and is_live_waiver_node(t_node)
                    ):
                        waived_targets.add(s)
                    if (
                        t in target_ids
                        and isinstance(s_node, dict)
                        and not bool(s_node.get("is_operator"))
                        and is_live_waiver_node(s_node)
                    ):
                        waived_targets.add(t)
                for wop_id, op_edges in op_edges_by_op.items():
                    wprops = snap_nodes.get(wop_id)
                    if not isinstance(wprops, dict):
                        continue
                    if wprops.get("op_type") != "IMPL":
                        continue
                    if wprops.get("label") not in WAIVER_LABELS:
                        continue
                    if not is_live_waiver_node(wprops):
                        continue
                    waived_targets |= _waived_targets_from_impl_operator(
                        op_edges, target_ids, snap_nodes, snap_labels,
                    )
            elif src_kind == "pg":
                from collections.abc import Mapping

                from . import record_serve

                org_id, graph_id = src_scope
                with sdk._scoped_pg_record(org_id) as (pg_conn, pg_cur):
                    pg_cur.execute(
                        "SELECT rel_type, src_label, src_key, tgt_label, tgt_key "
                        "FROM public.relation "
                        "WHERE org_id = %s AND graph_id = %s "
                        "AND rel_type IN ('approvedBy', 'waivedBy') "
                        "AND (src_key = ANY(%s) OR tgt_key = ANY(%s))",
                        (org_id, graph_id, remaining, remaining),
                    )
                    pairs_to_check: list[tuple[str, str, str]] = []
                    by_label: dict[str, set[str]] = {}
                    for row in pg_cur.fetchall():
                        vals = (
                            tuple(row.values())
                            if isinstance(row, Mapping)
                            else tuple(row)
                        )
                        if len(vals) < 5:
                            continue
                        _rtype, slbl, skey, tlbl, tkey = vals[:5]
                        if not isinstance(skey, str) or not isinstance(tkey, str) or skey == tkey:
                            continue
                        if skey in target_ids and skey not in waived_targets:
                            pairs_to_check.append((skey, str(tlbl or ""), tkey))
                            if tlbl:
                                by_label.setdefault(str(tlbl), set()).add(tkey)
                        if tkey in target_ids and tkey not in waived_targets:
                            pairs_to_check.append((tkey, str(slbl or ""), skey))
                            if slbl:
                                by_label.setdefault(str(slbl), set()).add(skey)
                    hydrated_waivers: dict[tuple[str, str], dict] = {}
                    for wlbl, wkeys in by_label.items():
                        if wlbl not in ("Point", "Subject", "Object", "Event", "Source"):
                            continue
                        batch = record_serve.read_nodes_batch(
                            pg_conn, org_id=org_id, graph_id=graph_id,
                            label=wlbl, keys=sorted(wkeys), cur=pg_cur,
                        )
                        for wk, wprops in batch.items():
                            hydrated_waivers[(wlbl, wk)] = wprops
                    for tid, wlbl, wkey in pairs_to_check:
                        wprops = hydrated_waivers.get((wlbl, wkey)) or ov_nodes.get(wkey)
                        if is_live_waiver_node(wprops):
                            waived_targets.add(tid)
    else:
        # FalkorDB graph-served waiver lookup — strictly index-anchored per label.
        from .live import EPISTEMIC_LABELS as _EPISTEMIC_LABELS

        grouped: dict[str, list[str]] = {}
        for tid in sorted(target_ids):
            lbl = target_labels.get(tid)
            if lbl in _EPISTEMIC_LABELS:
                grouped.setdefault(lbl, []).append(tid)
            else:
                for fallback_lbl in _EPISTEMIC_LABELS:
                    grouped.setdefault(fallback_lbl, []).append(tid)

        for lbl, tids in grouped.items():
            # Operator-based IMPL waivers (approvedBy / waivedBy).
            # Anchor on the operator's source endpoint (`idx = 0`) so fan-out
            # target siblings (`idx > 0`) never keep a waiver alive once the
            # approval/waiver decision is deprecated.
            for row in proj.g.ro_query(
                f"MATCH (t:{lbl}) WHERE t.id IN $ids "
                "WITH t "
                "MATCH (wop:Point {is_operator:true})-[rt:IMPL]->(t) "
                "WHERE wop.label IN ['approvedBy', 'waivedBy'] "
                "  AND coalesce(wop.outdated, false) = false "
                "WITH wop, t, rt "
                "MATCH (wop)-[rw:IMPL]->(w) "
                "WHERE coalesce(w.is_operator, false) = false "
                "  AND coalesce(w.id, w.eventId) <> t.id "
                "  AND ("
                "    (coalesce(rt.idx, 1) > 0 AND coalesce(rw.idx, -1) = 0) "
                "    OR ("
                "      coalesce(rt.idx, -1) = 0 "
                "      AND coalesce(rw.idx, 0) > 0 "
                "      AND ("
                "        w.eventKind IN ['decision', 'humanApproval'] "
                "        OR 'Subject' IN labels(w)"
                "      )"
                "    )"
                "  ) "
                "RETURN DISTINCT t.id, wop.status, coalesce(wop.outdated, false), "
                "       w.status, coalesce(w.outdated, false), "
                "       coalesce(w.isClosed, false), w.pipelineSlot",
                params={"ids": tids},
            ).result_set:
                tid = row[0]
                if not tid or tid in waived_targets:
                    continue
                wop_ok = is_live_waiver_node({
                    "status": row[1],
                    "outdated": bool(row[2]),
                })
                w_ok = is_live_waiver_node({
                    "status": row[3],
                    "outdated": bool(row[4]),
                    "isClosed": bool(row[5]),
                    "pipelineSlot": row[6],
                })
                if wop_ok and w_ok:
                    waived_targets.add(tid)

            # Direct approvedBy / waivedBy edges.
            rem_lbl = [tid for tid in tids if tid not in waived_targets]
            if not rem_lbl:
                continue
            for row in proj.g.ro_query(
                f"MATCH (t:{lbl}) WHERE t.id IN $ids "
                "WITH * "
                "MATCH (t)-[:approvedBy|waivedBy]-(w) "
                "RETURN DISTINCT t.id, w.status, coalesce(w.outdated, false), "
                "       coalesce(w.isClosed, false), w.pipelineSlot",
                params={"ids": rem_lbl},
            ).result_set:
                tid = row[0]
                if not tid or tid in waived_targets:
                    continue
                if is_live_waiver_node({
                    "status": row[1],
                    "outdated": bool(row[2]),
                    "isClosed": bool(row[3]),
                    "pipelineSlot": row[4],
                }):
                    waived_targets.add(tid)

    # Assemble deduplicated, deterministic violations per option_id.
    violations_by_option: dict[str, dict[tuple[str, str], dict]] = {}
    for opt_id, cid, op_id, rel_label, c_props, clbl in candidates:
        if (
            opt_id in waived_targets
            or cid in waived_targets
            or (op_id is not None and op_id in waived_targets)
        ):
            continue
        dedup_key = (cid, rel_label)
        bucket = violations_by_option.setdefault(opt_id, {})
        if dedup_key not in bucket:
            bucket[dedup_key] = {
                "id": cid,
                "name": constraint_display_name(c_props, cid),
                "kind": constraint_display_kind(c_props, clbl),
                "enforcement": "hard",
                "relation": rel_label,
            }

    return {
        opt_id: [bucket[k] for k in sorted(bucket)]
        for opt_id, bucket in violations_by_option.items()
    }


# ═══════════════════════════════════════════════════════════════════════════
# #16784 — Graph-first criteria discovery + idempotent Goal-criterion wiring
#
# Before `tortoise-decide` invents criteria in isolation, it discovers the
# active Goal Cascades and the linked priorities/rules/standards/strategies
# already in the graph. The discovery read is deterministic and read-only
# (`ro_query` — #15147): it returns candidates with a lexical rationale and
# their cascade ancestry, abstains cleanly when nothing matches, and honours
# an explicit soft opt-out for hypothetical scenarios. Wiring reuses the
# `#6671`/`#9631` operator identity through `resolve_or_create_operator`.
# ═══════════════════════════════════════════════════════════════════════════

#: Generic English + decision-task stopwords. Deliberately NOT company
#: jargon: relevance is lexical overlap against the graph's own text.
_ORG_CRITERIA_STOPWORDS = frozenset({
    "a", "an", "the", "and", "or", "but", "if", "then", "than",
    "of", "to", "in", "on", "at", "for", "with", "by", "from", "as",
    "is", "are", "was", "were", "be", "been", "being", "do", "does",
    "did", "has", "have", "had", "will", "would", "shall", "should",
    "can", "could", "may", "might", "must", "this", "that", "these",
    "those", "it", "its", "we", "our", "us", "you", "your", "they",
    "their", "them", "he", "she", "his", "her", "not", "no", "nor",
    "into", "over", "under", "about", "per", "via", "vs", "versus",
    "how", "what", "when", "where", "which", "who", "why", "whether",
    "decision", "decisions", "decide", "choose", "choosing", "choice",
    "option", "options", "pick", "select", "selection", "evaluate",
    "evaluation", "compare", "comparison", "criteria", "criterion", "best",
    "better", "new", "use", "using", "make", "making",
})

#: Governance entity kinds a Goal Cascade can pull into criteria discovery.
#: The registry's aliases are unioned in at query time (`read_filter_kinds`).
_ORG_CRITERIA_GOVERNANCE_BARE = (
    "goal", "indicator", "target", "rule", "standard", "strategy", "priority",
    "policy", "agreement", "requirement", "constraint", "budget", "outcome",
)

_ORG_CRITERIA_BUCKETS = (
    "goals", "indicators", "targets", "rules", "standards", "strategies",
    "priorities", "policies", "agreements", "requirements", "constraints",
    "budgets", "outcomes", "other",
)


def _governance_kinds(registry: object = None) -> list[str]:
    kinds = {f"core:{bare}" for bare in _ORG_CRITERIA_GOVERNANCE_BARE}
    kinds.update(_ORG_CRITERIA_GOVERNANCE_BARE)
    if registry is not None:
        for bare in _ORG_CRITERIA_GOVERNANCE_BARE:
            with contextlib.suppress(Exception):
                kinds.update(registry.read_filter_kinds(bare) or ())
    return sorted(kinds)


def _singularize_org_term(word: str) -> str:
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith(("sses", "xes", "zes", "ches", "shes")) and len(word) > 4:
        return word[:-2]
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        return word[:-1]
    return word


def _org_criteria_tokens(text: object) -> set[str]:
    words = re.findall(r"[a-z0-9]+", str(text or "").lower())
    out: set[str] = set()
    for word in words:
        if len(word) < 2 or word.isdigit() or word in _ORG_CRITERIA_STOPWORDS:
            continue
        stem = _singularize_org_term(word)
        if len(stem) < 2 or stem in _ORG_CRITERIA_STOPWORDS:
            continue
        out.add(stem)
    return out


def _org_criteria_bucket(raw_kind: object) -> str:
    bare = str(raw_kind or "").strip().lower().split(":")[-1]
    if bare in ("goal", "goals"):
        return "goals"
    if bare in ("indicator", "indicators", "dorametric"):
        return "indicators"
    if bare in ("target", "targets", "allocationtarget"):
        return "targets"
    if bare in ("rule", "rules"):
        return "rules"
    if bare in ("standard", "standards"):
        return "standards"
    if bare in ("strategy", "strategies"):
        return "strategies"
    if bare in ("priority", "priorities"):
        return "priorities"
    if bare in ("policy", "policies"):
        return "policies"
    if bare in ("agreement", "agreements", "fundingagreement"):
        return "agreements"
    if bare in ("requirement", "requirements", "condition"):
        return "requirements"
    if bare in ("constraint", "constraints"):
        return "constraints"
    if bare in ("budget", "budgets"):
        return "budgets"
    if bare in ("outcome", "outcomes"):
        return "outcomes"
    return "other"


class _GraphScopedProjection:
    def __init__(self, proj: object, graph: object) -> None:
        self._proj = proj
        self.g = graph

    def __getattr__(self, name: str) -> object:
        return getattr(self._proj, name)


class _GraphScopedSDK:
    """Delegate an SDK while reading from an explicit graph name (optional)."""

    def __init__(self, sdk: object, graph: str | None) -> None:
        self._sdk = sdk
        self._graph = graph

    def _get_proj(self) -> object:
        proj = self._sdk._get_proj()
        if not self._graph:
            return proj
        from .pack_state import _target_graph

        return _GraphScopedProjection(proj, _target_graph(self._sdk, self._graph))

    def __getattr__(self, name: str) -> object:
        return getattr(self._sdk, name)


def _list_active_goals(g: object, registry: object, *, visibility=None) -> list[dict]:
    """All active Goal entities (no alphabetical cap), projected like the UI."""
    from . import sense_making as _sm

    if registry is not None:
        goal_kinds = sorted(set(registry.read_filter_kinds("goal")))
    else:
        goal_kinds = ["goal", "core:goal"]
    scalar_map = _sm._entity_scalar_map("n")
    rows = g.ro_query(
        "MATCH (n:Object) WHERE n.objectKind IN $kinds "
        "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag "
        f"RETURN n.id AS eid, labels(n) AS labels, {scalar_map} AS props "
        "UNION ALL "
        "MATCH (n:Point) WHERE n.pointKind IN $kinds "
        "AND coalesce(n.is_operator, false) = false "
        "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag "
        f"RETURN n.id AS eid, labels(n) AS labels, {scalar_map} AS props",
        params={"kinds": goal_kinds},
    ).result_set
    goals: list[dict] = []
    seen: set[str] = set()
    for eid, lbls, raw_props in rows or ():
        if not eid or eid in seen:
            continue
        if visibility is not None and not _sm._admit_node(visibility, eid):
            continue
        props = dict(raw_props or {})
        if _sm._is_work_retracted(props):
            continue
        node = _sm._project_node(props, list(lbls or []), registry=registry)
        if node.get("is_terminal") or node.get("is_draft"):
            continue
        seen.add(eid)
        goals.append(node)
    goals.sort(key=lambda item: (
        str(item.get("title") or "").lower(), str(item.get("id") or "")
    ))
    return goals


def _goal_neighbor_context(
    g: object,
    goal_ids: list[str],
    *,
    registry: object = None,
    visibility=None,
) -> tuple[dict, list[str]]:
    """Linked governance neighbours (direct or operator-mediated), by goal id."""
    from . import sense_making as _sm

    out: dict[str, dict[str, dict]] = {gid: {} for gid in goal_ids}
    warnings: list[str] = []
    if not goal_ids:
        return out, warnings
    direct_body = (
        "MATCH (g)-[r]-(n) "
        "WHERE coalesce(n.is_operator, false) = false AND n.op_type IS NULL "
        "AND n <> g "
        "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
        "AND (n.objectKind IN $kinds OR n.pointKind IN $kinds) "
        "AND coalesce(n.outdated, false) = false "
        "AND coalesce(n.isClosed, false) = false "
        "AND coalesce(r.direction, '->') <> '-' "
        "RETURN gid, coalesce(n.id, n.eventId, n.url) AS nid, labels(n) AS labels, "
        "n.name AS name, n.content AS content, n.description AS description, "
        "n.objectKind AS objectKind, n.pointKind AS pointKind, n.status AS status, "
        "coalesce(r.label, type(r)) AS relation, type(r) AS mechanism, "
        "coalesce(n.outdated, false) AS outdated, "
        "coalesce(n.isClosed, false) AS isClosed, n.pipelineSlot AS pipelineSlot"
    )
    operator_body = (
        "MATCH (g)-[r1]-(op:Point {is_operator:true})-[r2]-(n) "
        "WHERE coalesce(op.status, 'live') = 'live' "
        "AND coalesce(op.outdated, false) = false "
        "AND coalesce(op.direction, r1.direction, r2.direction, '->') <> '-' "
        "AND coalesce(n.is_operator, false) = false AND n <> g "
        "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
        "AND (n.objectKind IN $kinds OR n.pointKind IN $kinds) "
        "AND coalesce(n.outdated, false) = false "
        "AND coalesce(n.isClosed, false) = false "
        "RETURN gid, coalesce(n.id, n.eventId, n.url) AS nid, labels(n) AS labels, "
        "n.name AS name, n.content AS content, n.description AS description, "
        "n.objectKind AS objectKind, n.pointKind AS pointKind, n.status AS status, "
        "coalesce(r2.label, op.label, type(r2)) AS relation, "
        "coalesce(op.op_type, type(r2)) AS mechanism, "
        "coalesce(n.outdated, false) AS outdated, "
        "coalesce(n.isClosed, false) AS isClosed, n.pipelineSlot AS pipelineSlot"
    )
    query = " UNION ".join(
        _sm._indexed_unwind_query(
            "g", "gids", [body], labels=("Object", "Point"), loop_var="gid"
        )
        for body in (direct_body, operator_body)
    )
    try:
        rows = g.ro_query(
            query,
            params={
                "gids": list(goal_ids),
                "kinds": _governance_kinds(registry),
            },
        ).result_set
    except Exception as exc:
        warnings.append(f"neighbor query failed: {exc}")
        return out, warnings
    for row in rows or ():
        if not row or len(row) < 14:
            continue
        (gid, nid, labels, name, content, description, object_kind,
         point_kind, status, relation, mechanism, outdated, is_closed,
         pipeline_slot) = row[:14]
        if not gid or not nid or gid not in out:
            continue
        if str(mechanism or "").strip().upper() == "NAND":
            continue
        if str(relation or "").strip() in ("NAND", "refutes", "mutuallyExclusive"):
            continue
        if visibility is not None and not _sm._admit_node(visibility, nid):
            continue
        raw_props = {
            "id": nid,
            "name": name,
            "content": content,
            "description": description,
            "objectKind": object_kind,
            "pointKind": point_kind,
            "status": status,
            "outdated": bool(outdated),
            "isClosed": bool(is_closed),
            "pipelineSlot": pipeline_slot,
        }
        if _sm._is_work_retracted(raw_props):
            continue
        node = _sm._project_node(
            raw_props, list(labels or []), registry=registry
        )
        if node.get("is_terminal") or node.get("is_draft"):
            continue
        kind = node.get("kind") or object_kind or point_kind
        out[gid][nid] = {
            "id": nid,
            "title": node.get("title") or name or content or nid,
            "description": node.get("description") or description,
            "kind": kind,
            "bucket": _org_criteria_bucket(kind),
            "relation": relation,
            "mechanism": mechanism,
        }
    return out, warnings


def _add_linked_goal_item(
    linked: dict[str, list[dict]],
    seen_linked: dict[str, set[str]],
    gid: str,
    node: dict,
    bucket: str | None = None,
) -> None:
    nid = node.get("id")
    if not nid or nid == gid:
        return
    b = bucket or _org_criteria_bucket(node.get("kind"))
    if b not in linked:
        b = "other"
    if nid in seen_linked[b]:
        return
    seen_linked[b].add(nid)
    linked[b].append({
        "id": nid,
        "title": node.get("title") or nid,
        "kind": node.get("kind"),
        "relation": node.get("relation"),
    })


def _discover_aggregate(payload: object, *, include_org_criteria: bool) -> dict:
    return {
        "candidates": [],
        "opted_out": bool(not include_org_criteria),
        "abstained": bool(include_org_criteria),
        "include_org_criteria": bool(include_org_criteria),
        "goals_examined": 0,
        "warnings": [],
        **(payload if isinstance(payload, dict) else {}),
    }


def discover_goal_criteria(
    sdk,
    decision_title: str,
    *,
    context: str = "",
    include_org_criteria: bool = True,
    graph: str | None = None,
    limit: int = 5,
    visibility=None,
) -> dict:
    """Discover applicable active Goal Cascades as candidate criteria (#16784).

    READ-ONLY: every graph statement here is a `ro_query` (#15147). Returns
    ``{candidates, opted_out, abstained, include_org_criteria, goals_examined,
    query, disclosure, warnings}``. With ``include_org_criteria=False`` it
    returns ``candidates=[]`` and ``opted_out=True`` plus an explicit
    disclosure — the soft opt-out for hypothetical scenarios. When no active
    goal matches the decision text it abstains cleanly (``candidates=[]``,
    ``abstained=True``).
    """
    query_text = " ".join(
        part for part in (str(decision_title or ""), str(context or "")) if part
    ).strip()
    if not include_org_criteria:
        disclosure = (
            "Organizational criteria discovery skipped (include_org_criteria=False): "
            "active Goal Cascades, priorities, rules, standards and strategies were "
            "deliberately NOT consulted for this decision."
        )
        return _discover_aggregate({
            "query": query_text,
            "disclosure": disclosure,
            "reason": "opted_out",
        }, include_org_criteria=False)

    query_terms = _org_criteria_tokens(query_text)
    if not query_terms:
        return _discover_aggregate({
            "query": query_text,
            "disclosure": None,
            "reason": "no decision title/context tokens to match",
            "goals_examined": 0,
        }, include_org_criteria=True)

    from . import sense_making as _sm

    scoped = _GraphScopedSDK(sdk, graph) if graph else sdk
    registry = _sm._safe_registry()
    warnings: list[str] = []
    try:
        g_handle = scoped._get_proj().g
        goals = _list_active_goals(g_handle, registry, visibility=visibility)
    except Exception as exc:
        return _discover_aggregate({
            "query": query_text,
            "disclosure": None,
            "reason": f"goal listing failed: {exc}",
            "goals_examined": 0,
            "abstained": False,
            "failed": True,
            "warnings": [f"goal listing failed: {exc}"],
        }, include_org_criteria=True)
    if not goals:
        return _discover_aggregate({
            "query": query_text,
            "disclosure": None,
            "reason": "no active goals in graph",
            "goals_examined": 0,
        }, include_org_criteria=True)

    goal_ids = [str(g.get("id")) for g in goals if g.get("id")]
    neighbours, kwarnings = _goal_neighbor_context(
        g_handle, goal_ids, registry=registry, visibility=visibility
    )
    warnings.extend(kwarnings)
    if kwarnings:
        return _discover_aggregate({
            "query": query_text,
            "disclosure": None,
            "reason": kwarnings[0],
            "goals_examined": len(goals),
            "abstained": False,
            "failed": True,
            "warnings": warnings,
        }, include_org_criteria=True)

    scored: list[dict] = []
    for goal in goals:
        gid = str(goal.get("id") or "")
        if not gid:
            continue
        primary_text = " ".join(
            str(part) for part in (goal.get("title"), goal.get("description"))
            if part
        )
        primary_terms = _org_criteria_tokens(primary_text)
        matched_primary = sorted(query_terms & primary_terms)
        match_evidence: list[dict] = []
        if matched_primary:
            match_evidence.append({
                "id": gid,
                "title": goal.get("title") or gid,
                "kind": goal.get("kind"),
                "role": "goal",
                "terms": matched_primary,
            })
        secondary_hits: set[str] = set()
        for nitem in (neighbours.get(gid) or {}).values():
            ntext = " ".join(
                str(part) for part in (nitem.get("title"), nitem.get("description"))
                if part
            )
            nterms = _org_criteria_tokens(ntext)
            hit = sorted(query_terms & nterms)
            if not hit:
                continue
            secondary_hits.update(hit)
            match_evidence.append({
                "id": nitem["id"],
                "title": nitem.get("title") or nitem["id"],
                "kind": nitem.get("kind"),
                "role": f"linked:{nitem.get('bucket') or 'other'}",
                "terms": hit,
            })
        matched_secondary = sorted(
            (query_terms & secondary_hits) - set(matched_primary)
        )
        if not matched_primary and not matched_secondary:
            continue
        score = 2.0 * len(matched_primary) + 1.0 * len(matched_secondary)
        scored.append({
            "goal": goal,
            "score": score,
            "matched_primary": matched_primary,
            "matched_secondary": matched_secondary,
            "match_evidence": match_evidence,
        })

    scored.sort(key=lambda item: (
        -item["score"],
        str(item["goal"].get("title") or "").lower(),
        str(item["goal"].get("id") or ""),
    ))
    cap = max(1, min(int(limit or 5), 50))
    candidates: list[dict] = []
    for item in scored[:cap]:
        goal = item["goal"]
        gid = str(goal.get("id"))
        try:
            cascade = _sm.goal_cascade_projection(
                scoped,
                gid,
                depth=2,
                include_related=False,
                include_drafts=False,
                visibility=visibility,
            )
        except Exception as exc:
            cascade = {}
            warnings.append(f"cascade projection failed for {gid}: {exc}")
        ancestry = []
        for parent in cascade.get("parent_contexts") or []:
            pid = parent.get("id")
            if not pid or pid == gid:
                continue
            ancestry.append({
                "id": pid,
                "title": parent.get("title"),
                "kind": parent.get("kind"),
                "bucket": _org_criteria_bucket(parent.get("kind")),
            })
        descendants = [
            {
                "id": n.get("id"),
                "title": n.get("title"),
                "kind": n.get("kind"),
                "tier": n.get("tier"),
                "bucket": _org_criteria_bucket(n.get("kind")),
            }
            for n in cascade.get("nodes") or []
            if n.get("id") and n.get("id") != gid
        ]
        linked: dict[str, list[dict]] = {bucket: [] for bucket in _ORG_CRITERIA_BUCKETS}
        seen_linked: dict[str, set[str]] = {bucket: set() for bucket in _ORG_CRITERIA_BUCKETS}

        for nitem in (neighbours.get(gid) or {}).values():
            _add_linked_goal_item(linked, seen_linked, gid, nitem, nitem.get("bucket"))
        for ind in cascade.get("indicators") or []:
            _add_linked_goal_item(linked, seen_linked, gid, ind, "indicators")
        for tgt in cascade.get("targets") or []:
            _add_linked_goal_item(linked, seen_linked, gid, tgt, "targets")
        for bucket_items in linked.values():
            bucket_items.sort(
                key=lambda n: (str(n.get("title") or "").lower(), str(n.get("id")))
            )

        rationale_bits = []
        if item["matched_primary"]:
            rationale_bits.append(
                "goal text matches: " + ", ".join(item["matched_primary"])
            )
        if item["matched_secondary"]:
            rationale_bits.append(
                "cascade context matches: " + ", ".join(item["matched_secondary"])
            )
        if ancestry:
            rationale_bits.append(
                "cascade ancestry: " + ", ".join(
                    str(a.get("title") or a.get("id")) for a in ancestry[:3]
                )
            )
        candidates.append({
            "id": gid,
            "kind": goal.get("kind"),
            "title": goal.get("title"),
            "description": goal.get("description"),
            "score": item["score"],
            "matched_terms": sorted(
                set(item["matched_primary"]) | set(item["matched_secondary"])
            ),
            "match_evidence": item["match_evidence"],
            "rationale": "; ".join(rationale_bits),
            "cascade_ancestry": ancestry,
            "cascade_descendants": descendants,
            "linked": linked,
        })

    return _discover_aggregate({
        "query": query_text,
        "disclosure": None,
        "reason": ("no matching active goals" if not candidates else None),
        "goals_examined": len(goals),
        "matched_goals": len(scored),
        "warnings": warnings,
    }, include_org_criteria=True) | {
        "candidates": candidates,
        "abstained": not bool(candidates),
    }


def prepare_goal_criteria_discovery(
    sdk,
    decision_data: dict,
    criteria: dict | None,
    *,
    report=None,
) -> tuple[dict, dict, list[str]]:
    """Run discovery + inject new Goal entity criteria (one shape, both doors)."""
    say = report or (lambda _line: None)
    data = decision_data or {}
    title = str(
        data.get("title") or data.get("context") or data.get("decision_context") or ""
    )
    context = str(data.get("decision_context") or data.get("context") or "")
    include = data.get("include_org_criteria", True) is not False
    discovery = discover_goal_criteria(
        sdk, title, context=context, include_org_criteria=include,
    )
    for warning in discovery.get("warnings") or []:
        say(f"  ⚠ org criteria: {warning}")
    out_criteria = dict(criteria or {})
    discovered_goal_ids: list[str] = []
    declared_option_ids = {
        str(spec.get("id"))
        for spec in (data.get("options") or {}).values()
        if isinstance(spec, dict) and spec.get("id")
    }
    if discovery.get("opted_out"):
        say(f"  ⚖ org criteria: {discovery.get('disclosure')}")
    elif discovery.get("failed"):
        say(f"  ⚠ org criteria discovery failed: {discovery.get('reason')}")
    elif discovery.get("candidates"):
        existing_criterion_ids = {
            str(spec.get("id"))
            for spec in out_criteria.values()
            if isinstance(spec, dict) and spec.get("id")
        }
        for cand in discovery["candidates"]:
            gid = str(cand["id"])
            if gid in declared_option_ids:
                say(f"  • org criterion {gid} is already an option in this "
                    "decision — not attached as a criterion")
                continue
            say(f"  ✓ org criterion {gid} ({cand.get('title') or gid}) — "
                f"{cand.get('rationale') or 'matched active Goal Cascade'}")
            if gid not in existing_criterion_ids:
                key = f"goal:{gid}"
                while key in out_criteria:
                    key += "_"
                out_criteria[key] = {"id": gid}
                existing_criterion_ids.add(gid)
            discovered_goal_ids.append(gid)
    elif discovery.get("abstained"):
        say("  • org criteria: no active Goal Cascade matched (abstained)")
    return out_criteria, discovery, discovered_goal_ids


def wire_goal_criteria(
    sdk,
    proj,
    goal_ids,
    option_ids,
    *,
    direction: str | None = "->",
    label: str | None = None,
    cache: dict | None = None,
    skip_pairs: set[tuple[str, str]] | None = None,
    report=None,
    on_operator=None,
) -> dict:
    """Attach discovered Goals as criteria, idempotently (#16784 / #6671).

    Wires one ``IMPL`` operator per (goal, option) through the shared
    ``resolve_or_create_operator`` writer, so a re-run reuses the existing
    operator instead of minting a twin. Default ``direction="->"`` avoids the
    bidirectional echo into a shared Goal criterion (#16673). ``skip_pairs``
    lets an entry point leave a caller-declared (goal, option) edge alone.
    """
    goals = [
        str(g["id"] if isinstance(g, dict) else g)
        for g in (goal_ids or [])
        if (g["id"] if isinstance(g, dict) else g)
    ]
    options = [str(o) for o in (option_ids or []) if o]
    # Preserve order while removing duplicate ids.
    goals = list(dict.fromkeys(goals))
    options = list(dict.fromkeys(options))
    blocked = skip_pairs or set()
    op_cache = cache if cache is not None else {}
    create_kwargs = {"direction": direction} if direction is not None else {}
    rows: list[dict] = []
    operator_ids: list[str] = []
    created = 0
    reused = 0
    for gid in goals:
        for oid in options:
            if gid == oid or (gid, oid) in blocked:
                continue
            row = {
                "goal_id": gid,
                "option_id": oid,
                "operator_id": None,
                "reused": False,
                "note": None,
            }
            try:
                op_id, was_reused, note = resolve_or_create_operator(
                    sdk, proj, "IMPL", gid, oid, label, op_cache,
                    create_kwargs=create_kwargs,
                )
            except Exception as exc:
                row["note"] = str(exc)
                rows.append(row)
                if report is not None:
                    report(f"  ⚠ goal criterion {gid} --IMPL--> {oid}: {exc}")
                continue
            row["operator_id"] = op_id
            row["reused"] = bool(was_reused)
            row["note"] = note
            if was_reused:
                reused += 1
            else:
                created += 1
            if op_id and op_id not in operator_ids:
                operator_ids.append(op_id)
            rows.append(row)
            if on_operator is not None:
                on_operator(row)
            if report is not None:
                suffix = f" (reused {op_id})" if was_reused else ""
                report(f"  ✓ goal criterion {gid} --IMPL--> {oid}{suffix}")
                if note:
                    report(f"  ⚠ goal criterion {gid} --IMPL--> {oid}: {note}")
    return {
        "goal_ids": goals,
        "option_ids": options,
        "wired": rows,
        "operator_ids": operator_ids,
        "created": created,
        "reused": reused,
    }
