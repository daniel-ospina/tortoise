"""Choice sets — the grammar, the journal, the write path and the reads (#15195).

The design is `docs/architecture/CHOICE-SETS.md`; this module is its engine
half. §3 is the grammar, §4 what each charge stores, §6 the write path, §7.4–§7.6
the reads and refusals, §9 the verification table.

One primitive: a **set** — a source entity, its members, and a charge derived
from one of six closed words.

    (Tortoise)  ──[competesWith · NAND]──▶ {Primitive, Mem0, Zep}
    (ProductA)  ──[hasPart      · IMPL]──▶ {vector recall, hybrid ranking}
    (market)    ──[participants · none]──▶ {Tortoise, Primitive, Mem0}

What this module OWNS, and why each part is not optional:

* **The journal is the membership, the ``hasMember`` edges are its carrier.**
  A `:GraphEvent` row per write (`SetCreated` / `MemberAdded` / `MemberRetired`),
  registered in ``sdk._GRAPH_EVENT_TYPES`` so the graph half lands, written with
  ``id=<setId>`` so the JSONL half lands, and replayed by a real fold arm in both
  graph engines so a rebuild cannot resurrect a retired member or forget a live
  one. ⛔ Without the replay arm a single set write makes ``rebuild_all`` /
  ``restore`` / ``recover_from_log`` RAISE (#3585 R8 fail-closed on an unknown
  record type) — the append door and the replay door are two separate registries
  and this module needs both.

* **``memberAdded`` carries a SNAPSHOT of the operator ids attributable to that
  ``(setId, member)``** — the complete current set, never a delta. The set's
  inventory is the UNION of those snapshots, which is what lets retirement delete
  exactly one set's pairs when two sets price the same pair, and what makes a
  rebuild reproduce the mapping (`_create_operator` takes no properties, so
  nothing else could survive).

* **Two-arm resolvability.** A set is resolvable iff (a) IDENTITY — its source
  node exists and still carries ≥1 ``hasMember`` edge — and (b) LIVENESS — the
  fold shows ≥1 live member. (b) alone would make a source-deleted set look
  alive; (a) alone would make a drained set look alive beside a live peer on the
  same source.

* **The write path is the only place that gates a caller.** Expansion (a currency
  write re-deriving pairs) SKIPS what the pre-flight would refuse and reports the
  skip in that write's own receipt, because a promotion has no reply to carry a
  third part.

The MCP surface is NOT wired here: a new tool or a ``graph_overview`` section is
a surface change needing the owner's approval and a ``config/surface-manifest.yml``
cut (`CONTRIBUTING.md`). The two entry points an MCP tool would call are
:func:`set_write` and :func:`read_choices`; :class:`TortoiseSDK` exposes them as
the private ``_choice_set_write`` / ``_choice_set_read`` doors.

Note: Tortoise's epistemic layer and Expectation Propagation (EP) mechanism
are patent pending (patent application filed).
"""
from __future__ import annotations

import contextlib
import json
import logging
import threading
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

_logger = logging.getLogger(__name__)

#: The lane every write in this module declares at the projection's write handle
#: (§17.1). One lane name for the whole feature: the set write path, the
#: expansion re-derivation and the delete cascade are one writer.
WRITE_LANE = "choice-sets"

#: The mint-or-find lock (§6.4). Re-entrant because a set write may cascade into
#: its own helpers (an expansion deletes before it re-records) and the delete
#: cascade shares it. Per-process, with the stated residual documented at
#: :func:`set_write`.
_WRITE_LOCK = threading.RLock()

# ── §3 · the grammar ────────────────────────────────────────────────────────
#
# THREE words, ONE per operator kind — the smallest complete grammar. The word
# decides the belief, so the write path takes no `charge` argument (a caller
# could otherwise supply a contradicting one) and a charge can never change in
# place: a different charge is a different word, i.e. `retire` + `add`.
#
# Each word is a relation the ontology already has:
#   mutuallyExclusive  NAND  — they cannot both hold (pick one). ONTOLOGY §8's
#                              Layer-2 `mutuallyExclusive`; a company's RIVALS and
#                              a decision's ALTERNATIVES are both this word.
#   hasPart            IMPL  — composition (the parent is made of these).
#                              `dcterms:hasPart`, BFO/Commons parthood, TRANSITIVE.
#   hasMember          none  — membership of a collection. OMG Commons/FIBO/
#                              schema.org/ORG. NON-transitive; a market's
#                              participants are exactly this (`hasMember` from
#                              the market), which is why there is no separate
#                              "participants" relation.
WORD_CHARGES: dict[str, str] = {
    "mutuallyExclusive": "NAND",
    "hasPart": "coherence",
    "hasMember": "none",
}

#: Ordered, so an error message lists the closed set in a stable order.
WORDS: tuple[str, ...] = tuple(WORD_CHARGES)

NONE_CHARGE = "none"

#: SYNONYMS, normalised on write and ECHOED in the reply (AX rule 1 class 2: a
#: meaning we supply is never silent). They exist so a caller who reaches for the
#: older, narrower spelling still lands on the relation that says the same thing.
#: ⛔ This is not a second vocabulary: the write stores the CANONICAL word, and the
#: reply names what it became.
WORD_SYNONYMS: dict[str, str] = {
    # a company's rivals and a decision's alternatives are one relation; the
    # SOURCE decides which reading applies.
    "competesWith": "mutuallyExclusive",
    "options": "mutuallyExclusive",
    # a market's members ARE members: `hasMember` from the market.
    "participants": "hasMember",
    # ⛔ `partner` is MEMBERSHIP, not its own relation: "these collaborate with the
    # source" is `hasMember` read as collaboration — which is what keeps
    # co-opetition expressible over ONE source (rival in one set, collaborator in
    # another). When the PARTNERSHIP ITSELF must be a thing (its own dates, terms,
    # a name other systems reference), FIBO's shape is the answer: make the
    # collaboration an entity and give it both parties as `hasMember`s.
    "partner": "hasMember",
}

#: WORDS WITH NO RELATION BEHIND THEM — refused, with a third part that is
#: performable. Each names the model that already holds the fact.
WORD_REDIRECTS: dict[str, str] = {
    "chosen": (
        "`chosen` is not a set word: what a decision settled is its `selectedIn` "
        "EDGES (one per chosen option, any number). WHAT TO DO: "
        "`link_entities('selectedIn', <option>, <the decision Event>)` — which "
        "also concludes the decision — and read it back with "
        "`graph_overview(section='choices', read='decision', decision=<id>)`."),
}

#: The three source buckets the closed table distinguishes (§3). ``entity``
#: covers product AND organisation, which the table gives the SAME three
#: combinations — so the buckets are three, not four.
MARKET = "market"
DECISION = "decision"
ENTITY = "entity"

PERMITTED: dict[str, frozenset[tuple[str, str]]] = {
    # a market's members are its members; nothing is asserted about them.
    MARKET: frozenset({(NONE_CHARGE, "hasMember")}),
    # a decision's alternatives exclude each other; what it CHOSE is `selectedIn`.
    DECISION: frozenset({("NAND", "mutuallyExclusive")}),
    ENTITY: frozenset({
        ("NAND", "mutuallyExclusive"),
        ("coherence", "hasPart"),
        (NONE_CHARGE, "hasMember"),
    }),
}

# ── §6.4 · the journal records ──────────────────────────────────────────────
SET_CREATED = "SetCreated"
MEMBER_ADDED = "MemberAdded"
MEMBER_RETIRED = "MemberRetired"

JOURNAL_TYPES: tuple[str, ...] = (SET_CREATED, MEMBER_ADDED, MEMBER_RETIRED)

#: The payload fields each kind carries, ALONGSIDE ``setId`` + ``recordKind``.
#: ONE declaration: the emit path writes them and the replay arm reconstructs
#: them from the JSONL record, so the two cannot disagree about the shape.
JOURNAL_FIELDS: dict[str, tuple[str, ...]] = {
    SET_CREATED: ("source", "word", "charge"),
    MEMBER_ADDED: ("member", "operator_ids", "choiceBinding"),
    MEMBER_RETIRED: ("member",),
}

RECORD_KIND = {
    SET_CREATED: "setCreated",
    MEMBER_ADDED: "memberAdded",
    MEMBER_RETIRED: "memberRetired",
}

SET_ID_PREFIX = "cs_"

# ── §7.6 · the sixteen refusal states, each with its own third part ────────
#
# The third part is the PERFORMABLE repair (AX rule 2): a state without one is a
# caller left with no route. `detail` varies per call; the repair does not.
REFUSAL_ANCHOR_ABSENT = "anchor absent"
REFUSAL_ANCHOR_AMBIGUOUS = "anchor ambiguous"
REFUSAL_GRAPH_UNREADABLE = "graph unreadable"
REFUSAL_UNKNOWN_SET = "unknown set or word"
REFUSAL_MEMBER_UNRESOLVED = "member unresolved"
REFUSAL_SOURCE_UNRESOLVED = "source unresolved"
REFUSAL_SOURCE_AS_MEMBER = "source listed as a member"
#: ⛔ RETIRED AS A REFUSAL (#15195). "a decision may ratify several only when it
#: records no `NAND` options set" was a workaround for the single-valued `outcome`
#: field; selection is now `selectedIn` edges, so ratifying several is ordinary and
#: there is nothing to refuse. The name is kept — and NOT in the state list — so a
#: reader searching for it finds where it went.
REFUSAL_TWO_RATIFIED = "two ratified options"
REFUSAL_MARKET_CHARGED = "market source charged"
REFUSAL_PAIR_PRICED = "pair already priced"
REFUSAL_BARE_EDGE = "pair carries a bare edge"
REFUSAL_AMBIGUOUS_SET = "ambiguous set"
REFUSAL_DERIVED_OVER_ASSERTED = "derived over asserted"
REFUSAL_KIND_PAIR = "kind pair not permitted"
REFUSAL_WORD_NOT_PERMITTED = "word not permitted for this source"
REFUSAL_JOURNAL_UNAVAILABLE = "journal unavailable"


def _refusal(state: str, detail: str, repair: str) -> str:
    """One refusal line: the state, exactly what failed, and what to do."""
    return f"{state}: {detail} — {repair}"


class SchemaUsageError(ValueError):
    """A usage error, NOT one of §7.6's fifteen states.

    §7.1/§7.4 pin these as schema rejections that emit NO refusal text: an empty
    ``members: []``, ``set`` on ``add``/``merge``/``browse``, ``participants``
    with neither ``set`` nor ``source``, ``decision`` with neither ``set`` nor
    ``decision``. Reporting one as a §7.6 state would tell a caller to perform a
    repair for a call that was never well-formed.
    """


# ── the fold ────────────────────────────────────────────────────────────────

@dataclass
class SetState:
    """One set's folded state — the journal read, never a stored property."""

    set_id: str
    source: str
    word: str
    charge: str
    #: member id → the COMPLETE operator-id snapshot for that (setId, member).
    live: dict[str, list[str]] = field(default_factory=dict)
    #: members whose LAST member record was a retirement.
    retired: set[str] = field(default_factory=set)

    @property
    def inventory(self) -> list[str]:
        """The UNION of the live snapshots — every operator this set owns."""
        seen: dict[str, None] = {}
        for ids in self.live.values():
            for oid in ids:
                seen.setdefault(oid, None)
        return list(seen)

    def snapshot_for(self, member: str) -> list[str]:
        return list(self.live.get(member, ()))


def fold_journal(rows: Iterable[JournalRow]) -> dict[str, SetState]:
    """Fold the journal rows into ``{setId: SetState}`` (§6.4).

    TWO fold rules, because the records are keyed differently:

    * ``setCreated`` folds **per setId**, last record wins — it is the
      enumeration anchor, and the only record a ``none`` set ever has;
    * the member records fold **per ``(setId, member)``**, last record wins, and
      a ``memberAdded`` AFTER a ``memberRetired`` **resurrects** the member (a
      mistaken retirement is recoverable, which is what makes a re-run of an
      interrupted ``merge`` a replay rather than a second write).
    """
    sets: dict[str, SetState] = {}
    for row in rows:
        payload = row.payload or {}
        set_id = payload.get("setId")
        if not set_id:
            continue
        if row.type == SET_CREATED:
            source = payload.get("source")
            word = payload.get("word")
            charge = payload.get("charge")
            if not (source and word and charge):
                continue
            prev = sets.get(set_id)
            state = SetState(set_id=set_id, source=source, word=word,
                             charge=charge)
            if prev is not None:
                # A re-emitted `setCreated` keeps whatever the member records
                # already said (nothing is lost by the anchor being re-stated).
                state.live = prev.live
                state.retired = prev.retired
            sets[set_id] = state
        elif row.type == MEMBER_ADDED:
            state = sets.get(set_id)
            member = payload.get("member")
            if state is None or not member:
                continue
            state.retired.discard(member)
            state.live[member] = list(payload.get("operator_ids") or [])
        elif row.type == MEMBER_RETIRED:
            state = sets.get(set_id)
            member = payload.get("member")
            if state is None or not member:
                continue
            state.live.pop(member, None)
            state.retired.add(member)
    return sets


# ── the journal readers/writer ────────────────────────────────────────────


def _journal_rows_from_record(
    proj, *, conn=None, cur=None
) -> list[tuple]:
    """`read_journal`'s record home — the SAME `(seq, event_id, type, payload)`
    tuple shape the graph query returns, so the fold below is one loop.

    The record's `payload` is `jsonb`, so the tuple carries a dict where the graph
    carries JSON text; the fold handles both (`json.loads` only for a string), so
    the two doors converge on ONE row type rather than two.

    ⛔ A MISSING TENANT/DSN RAISES. An empty list here would fold to "no choice
    sets exist" — a wrong answer indistinguishable from the truth.
    """
    from . import event_record

    tenant = event_record.resolve_tenant_for_proj(proj)
    if tenant is None:
        raise RuntimeError(
            "choice_sets reads its journal from the RECORD in this mode ("
            f"{event_record.MODE_ENV}={event_record.event_store_mode()}) but no "
            "(org_id, graph_id) tenant is resolvable for this projection — an "
            "empty fold would report that every choice set is empty (#13094).")
    org_id, graph_id = tenant
    # ⛔ THE COVERAGE GATE (`#15857`): an empty or partial fold reports every
    # choice set as EMPTY (or as the last state the record happened to hold),
    # which is a valid answer — indistinguishable from the truth.
    event_record.require_record_coverage(proj, tenant=tenant)
    if conn is not None:
        rows = event_record.record_journal_rows(
            conn, org_id=org_id, graph_id=graph_id, types=list(JOURNAL_TYPES),
            cur=cur,
        )
    else:
        owned_conn = event_record.open_record_for_read()
        try:
            rows = event_record.record_journal_rows(
                owned_conn, org_id=org_id, graph_id=graph_id,
                types=list(JOURNAL_TYPES),
            )
        finally:
            with contextlib.suppress(Exception):
                owned_conn.close()
    return [(row["seq"], row["event_id"], row["type"], row["payload"])
            for row in rows]


@dataclass(frozen=True)
class JournalRow:
    seq: int
    event_id: str
    type: str
    payload: dict


def read_journal(proj, *, conn=None, cur=None) -> list[JournalRow]:
    """Every journal row, in journal order (§6.4's record carrier).

    The carrier is the ``:GraphEvent`` label ``_emit_event`` actually writes: the
    ``seq`` counter orders the records, so "last record wins" is a fold over this
    list. ``event_id`` is the tiebreak (a ULID, so it orders by mint time) —
    ``seq`` is allocated atomically per graph and is the primary order.

    ⛔ #13094 PR 1 — ``record_read``/``record_only`` read `public.graph_event`
    instead (`event_record.record_journal_rows`, keyset-paged by `(seq,
    event_id)`). THIS IS NOT OPTIONAL ONCE THE STRIP LANDS: every choice-set read
    on this module folds this journal, so leaving it on the graph would make
    every set read EMPTY after the cutover — silently, since an empty fold is a
    valid answer. A missing tenant in a record-reading mode is therefore a
    `RuntimeError`, never `[]`.
    """
    from . import event_record

    if event_record.reads_from_record():
        rows = _journal_rows_from_record(proj, conn=conn, cur=cur)
    else:
        _ro = getattr(proj.g, "ro_query", proj.g.query)
        rows = _ro(
            "MATCH (e:GraphEvent) WHERE e.type IN $types "
            "RETURN e.seq, e.event_id, e.type, e.payload "
            "ORDER BY e.seq, e.event_id",
            params={"types": list(JOURNAL_TYPES)},
        ).result_set
    out: list[JournalRow] = []
    for seq, event_id, type_, raw in rows or []:
        if not type_:
            continue
        try:
            payload = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
        except (TypeError, ValueError):
            # An unreadable payload is not a set record we can fold; it is
            # skipped rather than guessed at, and named.
            _logger.warning(
                "choice_sets: unreadable journal payload for %r (%r) — skipped",
                type_, event_id)
            continue
        out.append(JournalRow(seq=int(seq or 0), event_id=str(event_id or ""),
                              type=str(type_), payload=payload))
    return out


def _batch_bindings(rows: Iterable[JournalRow], batch_id: str) -> dict[int, dict]:
    """Keep the first committed binding per canonical item, independent of
    later membership snapshots, including retirements and other batches.
    """
    bindings = {}
    for row in rows:
        binding = row.payload.get("choiceBinding")
        if row.type == MEMBER_ADDED and binding and binding["batch"] == batch_id:
            bindings.setdefault(binding["index"], binding)
    return bindings


_CARRIER_MATCH = (
    "MATCH (s)-[r:hasMember]->(m) WHERE coalesce(s.id, s.eventId) = $source "
    "AND coalesce(m.id, m.eventId) IN $members "
)


def _partial_period(proj) -> str | None:
    """Identify one uninterrupted period of partial PostgreSQL cache coverage."""
    from .residency import DECLARATION_META_KEY

    rows = proj.g.ro_query(
        "MATCH (n:Meta {key:$key}) WHERE n.coverage = 'partial' RETURN n.partial_since",
        params={"key": DECLARATION_META_KEY},
    ).result_set
    return rows[0][0] if len(rows) == 1 else None


def _bound_nodes(sdk, proj, binding: dict, fresh: dict[int, NodeInfo]) -> list[NodeInfo]:
    """Replay stable IDs only. Unkeyed Events belong to the current delivery."""
    endpoints = binding["endpoints"]
    token = binding.get("carrierToken")
    # A legacy binding cannot prove that its original edge survived.
    if not token:
        return []
    if {i for i, endpoint in enumerate(endpoints) if endpoint is None} != fresh.keys():
        return []
    keys = [endpoint[0] for endpoint in endpoints if endpoint is not None]
    keys.extend(binding[key] for key in ("carrierSource", "carrierMember") if key in binding)
    resident: set[str] = set()
    nodes = read_nodes(proj, keys, resident=resident)
    result = []
    for i, endpoint in enumerate(endpoints):
        if endpoint is None:
            result.append(fresh[i])
            continue
        key, label, created_at = endpoint
        node = nodes.get(key)
        if (not node or node.id != key or label not in node.labels or not _currency(node)[0]
                or node.props.get("createdAt") != created_at):
            return []
        result.append(node)
    # Deletion severs the original carrier even if the ID is recycled.
    # A fresh source cannot witness the first delivery's stable members.
    source = binding["carrierSource"] if 0 in fresh else result[0].id
    members = {endpoint[0] for endpoint in endpoints[1:] if endpoint is not None}
    if not members and 0 not in fresh:
        members.add(binding["carrierMember"])
    # Only this binding's skipped projections can explain a missing token
    # between resident endpoints. Older bindings have no such exemption.
    unprojected = set(binding.get("unprojectedMembers") or ())
    hot = members & resident if source in resident else set()
    if hot & unprojected:
        # PostgreSQL keeps the immutable binding across cache rebuilds.
        # Once coverage is complete, only the projected token counts.
        if sdk._pg_record_scope() is not None:
            period = _partial_period(proj)
            partial = bool(period) and period == binding.get("partialPeriod")
        else:
            partial = sdk._has_skipped_cache_writes()
        if partial:
            hot -= unprojected
    if hot:
        rows = proj.g.ro_query(
            _CARRIER_MATCH + "AND $token IN coalesce(r.carrierTokens, []) "
            "RETURN DISTINCT coalesce(m.id, m.eventId)",
            params={"source": source, "members": list(hot), "token": token},
        ).result_set
        if {row[0] for row in rows} != hot:
            return []
    for member in members - hot:
        if source not in nodes or member not in nodes or not sdk._has_edge_in_record(
                source, member, "hasMember", carrier_token=token,
                endpoint_labels=(_epistemic_label(nodes[source]), _epistemic_label(nodes[member]))):
            return []
    return result


def _emit_journal(sdk, kind: str, set_id: str, **fields) -> None:
    """Append ONE journal record to BOTH halves (§6.4's append door).

    ``id=<setId>`` is what makes the JSONL replay half land: ``_emit_event``
    writes the graph store for a type in ``_GRAPH_EVENT_TYPES`` and the journal
    half only when an ``id``/``point`` is supplied — an unregistered kind, or a
    registered one with no id, is a silent no-op.

    ⛔ The payload fields ride ``**fields`` as well as ``payload``: the graph row
    carries the dict, and the JSONL row carries the same names at top level, so
    the replay arm can rebuild the record. Without that the replayed journal would
    hold rows whose fields are all missing.
    """
    payload = {"setId": set_id, "recordKind": RECORD_KIND[kind], **fields}
    sdk._emit_event(kind, payload, id=set_id, **payload)


# ── node reads ──────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class NodeInfo:
    id: str
    labels: tuple[str, ...]
    props: dict

    @property
    def kind(self) -> str:
        """The node's LOCAL kind name, lowercased, without its namespace.

        The four layer properties are read in the order Subject → Object →
        Event → Point's own, because a node carries exactly one in practice and
        the order only decides the case where a hybrid carries two.
        """
        for prop in ("eventKind", "objectKind", "subjectKind", "pointKind"):
            value = self.props.get(prop)
            if isinstance(value, str) and value.strip():
                return value.strip().lower().rsplit(":", 1)[-1]
        return ""

    @property
    def display(self) -> str:
        for prop in ("name", "content", "subject", "title"):
            value = self.props.get(prop)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return self.id


@contextlib.contextmanager
def _pg_record_scope_for_proj(proj):
    """Open one tenant-bound Postgres record connection when the record is armed.

    Yields ``(conn, org_id, graph_id)`` when ``TORTOISE_RECORD_DSN`` is set and a
    tenant is resolvable for *proj*; otherwise yields ``None`` (the embedded /
    graph-only shape stays byte-identical). The caller closes nothing: this scope
    owns the handle.
    """
    from . import event_record, record_writer

    if record_writer.record_dsn() is None:
        yield None
        return
    tenant = event_record.resolve_tenant_for_proj(proj)
    if tenant is None:
        yield None
        return
    conn = event_record.open_record_for_read()
    try:
        yield (conn, tenant[0], tenant[1])
    finally:
        with contextlib.suppress(Exception):
            conn.close()


def _record_nodes_for_ids(proj, ids: Iterable[str]) -> dict[str, NodeInfo]:
    """Resolve *ids* from the Postgres record when FalkorDB evicted them (#17511)."""
    from . import record_serve
    from .live import EPISTEMIC_LABELS

    wanted = [i for i in dict.fromkeys(ids) if i]
    if not wanted:
        return {}
    out: dict[str, NodeInfo] = {}
    with _pg_record_scope_for_proj(proj) as scope:
        if scope is None:
            return {}
        conn, org_id, graph_id = scope
        for label in EPISTEMIC_LABELS:
            batch = record_serve.read_nodes_batch(
                conn, org_id=org_id, graph_id=graph_id,
                label=label, keys=wanted,
            )
            for node_id, props in (batch or {}).items():
                if not node_id or not isinstance(props, dict):
                    continue
                canonical = str(
                    props.get("id") or props.get("eventId") or node_id)
                info = NodeInfo(
                    id=canonical,
                    labels=(label,),
                    props=dict(props),
                )
                aliases = [canonical]
                if label == "Event":
                    for key in ("id", "eventId"):
                        value = props.get(key)
                        if value and str(value) in wanted:
                            aliases.append(str(value))
                for alias in aliases:
                    out.setdefault(alias, info)
    return out


def _record_source_edge_ids(proj, ids: Iterable[str]) -> set[str]:
    """Sources carrying >=1 ``hasMember`` edge in the Postgres record (#17511)."""
    wanted = [i for i in dict.fromkeys(ids) if i]
    if not wanted:
        return set()
    out: set[str] = set()
    with _pg_record_scope_for_proj(proj) as scope:
        if scope is None:
            return set()
        conn, org_id, graph_id = scope
        from .record_projection import scope_connection

        cur = scope_connection(conn, org_id)
        try:
            cur.execute(
                "SELECT DISTINCT src_key FROM public.relation "
                "WHERE org_id = %s AND graph_id = %s "
                "AND rel_type = 'hasMember' AND src_key = ANY(%s)",
                (org_id, graph_id, wanted),
            )
            rows = cur.fetchall()
        finally:
            with contextlib.suppress(Exception):
                cur.close()
        for row in rows or ():
            if row and row[0]:
                out.add(str(row[0]))
    return out


_RECORD_TABLE_BY_LABEL = {
    "Point": "point",
    "Subject": "subject",
    "Object": "object",
    "Event": "event",
}
_RECORD_NAME_FIELDS = {
    "Point": ("content", "(props->>'name')", "(props->>'content')",
              "(props->>'subject')"),
    "Subject": ("name", "(props->>'name')", "(props->>'content')",
                "(props->>'subject')"),
    "Object": ("name", "(props->>'name')", "(props->>'content')",
               "(props->>'subject')"),
    "Event": ("subject", "name", "content", "(props->>'subject')",
              "(props->>'name')", "(props->>'content')"),
}


def _jsonl_truth_snapshot(proj) -> dict | None:
    provider = getattr(proj, "_choice_set_truth_snapshot", None)
    if not callable(provider):
        return None
    return provider()


def _normalized_record_props(props: dict) -> dict:
    from .skos_kind_resolver import normalize_kind_aliases

    out = dict(props)
    normalize_kind_aliases(out)
    return out


def _jsonl_nodes_for_ids(proj, ids: Iterable[str]) -> dict[str, NodeInfo]:
    """Resolve *ids* from the JSONL truth snapshot (#17511)."""
    from .live import EPISTEMIC_LABELS

    snapshot = _jsonl_truth_snapshot(proj)
    if not snapshot:
        return {}
    wanted = [i for i in dict.fromkeys(ids) if i]
    if not wanted:
        return {}
    nodes = snapshot.get("nodes") or {}
    labels = snapshot.get("labels") or {}
    aliases = snapshot.get("aliases") or {}
    wanted_set = set(wanted)
    alias_map: dict[str, list[str]] = {}
    for alias, canonical in aliases.items():
        if isinstance(alias, str) and isinstance(canonical, str):
            alias_map.setdefault(canonical, []).append(alias)
    out: dict[str, NodeInfo] = {}
    for key, props in nodes.items():
        if not isinstance(props, dict):
            continue
        label = labels.get(key)
        if label not in EPISTEMIC_LABELS:
            continue
        props = _normalized_record_props(props)
        canonical = str(props.get("id") or props.get("eventId") or key)
        node_aliases = [str(key), canonical, *alias_map.get(str(key), ())]
        if label == "Event":
            for alias_key in ("id", "eventId"):
                value = props.get(alias_key)
                if value:
                    node_aliases.append(str(value))
        if not (set(node_aliases) & wanted_set):
            continue
        info = NodeInfo(id=canonical, labels=(label,), props=dict(props))
        for alias in node_aliases:
            if alias == canonical or alias in wanted_set:
                out.setdefault(alias, info)
    return out


def _jsonl_name_holders(proj, value: str) -> dict[str, NodeInfo]:
    from .live import EPISTEMIC_LABELS

    snapshot = _jsonl_truth_snapshot(proj)
    if not snapshot:
        return {}
    needle = value.lower()
    out: dict[str, NodeInfo] = {}
    nodes = snapshot.get("nodes") or {}
    labels = snapshot.get("labels") or {}
    for key, props in nodes.items():
        if not isinstance(props, dict):
            continue
        label = labels.get(key)
        if label not in EPISTEMIC_LABELS:
            continue
        props = _normalized_record_props(props)
        if not any(
            isinstance(props.get(field), str)
            and props[field].lower() == needle
            for field in ("name", "content", "subject")
        ):
            continue
        canonical = str(props.get("id") or props.get("eventId") or key)
        out.setdefault(canonical, NodeInfo(
            id=canonical, labels=(label,), props=dict(props)))
    return out


def _jsonl_anchors(proj, kind: str) -> list[tuple[str, dict]]:
    snapshot = _jsonl_truth_snapshot(proj)
    if not snapshot:
        return []
    needle = kind.lower()
    out: list[tuple[str, dict]] = []
    nodes = snapshot.get("nodes") or {}
    labels = snapshot.get("labels") or {}
    for key, props in nodes.items():
        if not isinstance(props, dict) or labels.get(key) != "Subject":
            continue
        props = _normalized_record_props(props)
        subject_kind = props.get("subjectKind")
        if not (isinstance(subject_kind, str)
                and needle in subject_kind.lower()):
            continue
        canonical = str(props.get("id") or key)
        out.append((canonical, dict(props)))
    return out


def _record_name_holders(proj, value: str) -> dict[str, NodeInfo]:
    """Record-resident nodes matching *value* by name/content/subject (#17511)."""
    from . import record_serve

    needle = value.lower()
    out: dict[str, NodeInfo] = {}
    hits_provider = getattr(proj, "_choice_set_record_name_hits", None)
    if callable(hits_provider):
        for node_id, hit in (hits_provider(value) or {}).items():
            props = hit.get("props") if isinstance(hit, dict) else None
            label = hit.get("label") if isinstance(hit, dict) else None
            if not node_id or not isinstance(props, dict) or not label:
                continue
            canonical = str(props.get("id") or node_id)
            out.setdefault(canonical, NodeInfo(
                id=canonical, labels=(str(label),), props=dict(props)))
    with _pg_record_scope_for_proj(proj) as scope:
        if scope is None:
            return out
        conn, org_id, graph_id = scope
        from .record_projection import scope_connection

        cur = scope_connection(conn, org_id)
        try:
            # Object/Subject used the indexed record-name lookup above; only
            # Point/Event need the remaining exact text match.
            for label in ("Point", "Event"):
                table = _RECORD_TABLE_BY_LABEL[label]
                fields = _RECORD_NAME_FIELDS[label]
                where = " OR ".join(
                    f"lower(coalesce({field}, '')) = %s" for field in fields)
                cur.execute(
                    f"SELECT node_key FROM public.{table} "
                    f"WHERE org_id = %s AND graph_id = %s AND ({where})",
                    (org_id, graph_id, *([needle] * len(fields))),
                )
                keys = [str(row[0]) for row in (cur.fetchall() or ())
                        if row and row[0]]
                if not keys:
                    continue
                batch = record_serve.read_nodes_batch(
                    conn, org_id=org_id, graph_id=graph_id,
                    label=label, keys=keys, cur=cur,
                )
                for node_id, props in (batch or {}).items():
                    if not node_id or not isinstance(props, dict):
                        continue
                    canonical = str(
                        props.get("id") or props.get("eventId") or node_id)
                    out.setdefault(canonical, NodeInfo(
                        id=canonical, labels=(label,), props=dict(props)))
        finally:
            with contextlib.suppress(Exception):
                cur.close()
    return out


def _record_anchors(proj, kind: str) -> list[tuple[str, dict]]:
    """Record-resident Subject anchors whose subjectKind contains *kind* (#17511)."""
    from . import record_serve

    out: list[tuple[str, dict]] = []
    with _pg_record_scope_for_proj(proj) as scope:
        if scope is None:
            return []
        conn, org_id, graph_id = scope
        from .record_projection import scope_connection

        cur = scope_connection(conn, org_id)
        try:
            cur.execute(
                "SELECT node_key FROM public.subject "
                "WHERE org_id = %s AND graph_id = %s AND "
                "lower(coalesce(subject_kind, props->>'subjectKind', '')) "
                "LIKE %s",
                (org_id, graph_id, f"%{kind.lower()}%"),
            )
            keys = [str(row[0]) for row in (cur.fetchall() or ())
                    if row and row[0]]
            if keys:
                batch = record_serve.read_nodes_batch(
                    conn, org_id=org_id, graph_id=graph_id,
                    label="Subject", keys=keys, cur=cur,
                )
                for node_id, props in (batch or {}).items():
                    if node_id and isinstance(props, dict):
                        canonical = str(props.get("id") or node_id)
                        out.append((canonical, dict(props)))
        finally:
            with contextlib.suppress(Exception):
                cur.close()
    return out


def read_nodes(proj, ids: Iterable[str], *,
               resident: set[str] | None = None) -> dict[str, NodeInfo]:
    """``{id: NodeInfo}`` for every id that resolves to an epistemic node.

    ID-ANCHORED per label (``live.epistemic_label_queries``), not a label-less
    ``MATCH (n {id:$id})``: the indexes are per-(label, property), so dropping the
    label turns every one of these reads into a full scan (the #7853 rule the
    whole package follows). An ``:Event`` is addressable by ``eventId`` as well
    as ``id`` (#16919, matching ``sdk._rank_options``) and returns its canonical
    ``coalesce(id, eventId)`` identity.

    ⛔ KEYED BY ADDRESS, NOT BY NODE: a dual-key ``:Event`` appears under its
    canonical id and under the requested ``eventId`` alias (both pointing at the
    same ``NodeInfo``), so ``len()``/``.values()`` count ADDRESSES, not nodes —
    index by key. An exact ``id`` key wins over another node's ``eventId`` alias
    (``setdefault``, Point rows first).
    """
    from .live import EPISTEMIC_LABELS, epistemic_label_queries

    wanted = [i for i in dict.fromkeys(ids) if i]
    if not wanted:
        return {}
    queries = dict(zip(
        EPISTEMIC_LABELS,
        epistemic_label_queries(
            "MATCH (n:{label}) WHERE n.id IN $ids "
            "RETURN n.id, labels(n), properties(n)"),
        strict=True))
    queries["Event"] = (
        "MATCH (n:Event) WHERE (n.id IN $ids OR n.eventId IN $ids) "
        "RETURN coalesce(n.id, n.eventId), labels(n), properties(n)")
    out: dict[str, NodeInfo] = {}
    for query in queries.values():
        for node_id, labels, props in proj.g.query(
                query, params={"ids": wanted}).result_set:
            if not node_id:
                continue
            canonical = str(node_id)
            info = NodeInfo(
                id=canonical,
                labels=tuple(lbl for lbl in (labels or ()) if lbl),
                props=dict(props or {}),
            )
            aliases = [canonical]
            if "Event" in info.labels:
                for key in ("id", "eventId"):
                    value = info.props.get(key)
                    if value and str(value) in wanted:
                        aliases.append(str(value))
            for alias in aliases:
                out.setdefault(alias, info)
    if resident is not None:
        resident.update(out)
    missing = [i for i in wanted if i not in out]
    if missing:
        for alias, info in _record_nodes_for_ids(proj, missing).items():
            out.setdefault(alias, info)
    missing = [i for i in wanted if i not in out]
    if missing:
        for alias, info in _jsonl_nodes_for_ids(proj, missing).items():
            out.setdefault(alias, info)
    return out


def _canonical_ids(proj, ids: Iterable[str]) -> list[str]:
    """Map each alias (e.g. an Event's ``eventId``) to its canonical id.

    Unresolvable ids are kept verbatim so a missing id still misses the fold.
    """
    wanted = [i for i in dict.fromkeys(ids) if i]
    if not wanted:
        return []
    nodes = read_nodes(proj, wanted)
    return list(dict.fromkeys(
        nodes[i].id if i in nodes else i for i in wanted))


def _bucket_of(node: NodeInfo | None) -> str:
    """Which row of §3's closed table this source falls in.

    ``market`` and ``decision`` are the two kinds the table treats differently
    from a plain entity; every other kind — product, organisation, a feature, a
    kindless Point — takes the ``entity`` row. That is the PERMISSIVE default on
    purpose: the table's job here is to make the three PROHIBITIONS unwritable
    (a charged market, ``options``/``chosen`` at a product, ``partner`` at a
    market), and refusing an unkinded entity would invent a restriction §3 does
    not state.
    """
    from .lifecycle_vocabulary import names_a_decision

    if node is None:
        return ENTITY
    kind = node.kind
    if names_a_decision(kind):
        return DECISION
    if kind == "market":
        return MARKET
    return ENTITY


def _currency(node: NodeInfo | None) -> tuple[bool, str | None]:
    """``(is_current, bucket_word)`` for one node, from the SHIPPED axes.

    The seven words of §7.5 (plus a terminal stage's own id) all come from
    ``live.ending_axes`` — the ONE declaration of the currency rule — so this
    renderer cannot drift from the predicate the reads filter with. A missing
    node is NOT current and has no word of its own; the caller decides what that
    means (a hidden member is reported ``retired``, §7.5's eighth form).
    """
    from .live import TERMINAL_EXCLUDED_STATUSES, ending_axes

    if node is None:
        return False, None
    status = node.props.get("status")
    axes = ending_axes(
        status, bool(node.props.get("outdated")),
        is_closed=node.props.get("isClosed"),
        stage_slot=node.props.get("pipelineSlot"),
    )
    if not axes:
        return True, None
    if "status" in axes and (status or "") in TERMINAL_EXCLUDED_STATUSES:
        return False, str(status)
    if "outdated" in axes:
        return False, "outdated"
    if "isClosed" in axes:
        return False, "closed"
    stage = node.props.get("pipelineStageId") or node.props.get("pipelineSlot")
    return False, str(stage or "terminal")


def _priceable(node: NodeInfo | None) -> bool:
    """Does this member PRICE pairs? — current AND not a draft (§6.3).

    ⛔ A `draft` member is counted in `N members` but prices NO pairs until it is
    promoted: a draft is CURRENT (not-yet-published, not dead) and EP-INERT, and
    `_live_only(include_draft=False)` is the shipped way to say both. Reads pass
    `include_draft=True` (§7.5 — a draft is RETURNED for labelling); the pair
    projection must not, or `n + C(n,2)` would count a member that carries no
    belief at all.
    """
    from .live import DRAFT_STATUS

    if node is None or not _currency(node)[0]:
        return False
    return str(node.props.get("status") or "") != DRAFT_STATUS


def _source_edge_ids(proj, ids: Iterable[str]) -> set[str]:
    """Sources that still carry ≥1 ``hasMember`` edge — §6.1's IDENTITY arm.

    ⛔ The BARE edge survives a retirement and is never a liveness signal: this
    answers "is this still a set at all", never "does it still have members".
    """
    wanted = [i for i in dict.fromkeys(ids) if i]
    if not wanted:
        return set()
    rows = proj.g.query(
        "MATCH (s)-[:hasMember]->() "
        "WHERE coalesce(s.id, s.eventId) IN $ids "
        "RETURN DISTINCT coalesce(s.id, s.eventId)",
        params={"ids": wanted},
    ).result_set
    found = {str(r[0]) for r in rows or [] if r and r[0]}
    missing = [i for i in wanted if i not in found]
    if missing:
        found |= _record_source_edge_ids(proj, missing)
    missing = [i for i in wanted if i not in found]
    if missing:
        snapshot = _jsonl_truth_snapshot(proj)
        if snapshot:
            wanted_set = set(missing)
            aliases = snapshot.get("aliases") or {}
            for edge in snapshot.get("edges") or ():
                if edge.get("rel") != "hasMember":
                    continue
                src = edge.get("src")
                if not isinstance(src, str):
                    continue
                candidates = {src, str(aliases.get(src) or src)}
                if candidates & wanted_set:
                    found |= candidates
    return found


# ── receipts (§6.3) ─────────────────────────────────────────────────────────

def _plural(count: int, singular: str, plural: str | None = None) -> str:
    return singular if count == 1 else (plural or singular + "s")


def _aggregate_skips(
    skipped: list[tuple[int, str]] | None,
) -> list[tuple[int, str]]:
    """Collapse per-pair skip entries into ONE ``(count, reason)`` per reason."""
    if not skipped:
        return []
    order: list[str] = []
    counts: dict[str, int] = {}
    for count, reason in skipped:
        if reason not in counts:
            counts[reason] = 0
            order.append(reason)
        counts[reason] += count
    return [(counts[reason], reason) for reason in order]


def _receipt(
    *,
    marker: str | None = None,
    create: tuple[int, str, str] | None = None,
    retired: int = 0,
    added: int = 0,
    already: int = 0,
    removed: int = 0,
    couplings_added: int = 0,
    mitigations: int = 0,
    # One entry PER PAIR — `(count, reason)` — because the body aggregates them
    # into one clause per reason (`_aggregate_skips`) and unpacks each pair.
    # Annotated `list[str]` before this change, which is what `mypy tortoise/`
    # rejected as `str-unpack` at both unpack sites; every caller already passed
    # pairs. `main` reached the same annotation independently (#15505), so this
    # branch's contribution here is the reasoning, not the type.
    skipped: list[tuple[int, str]] | None = None,
    now_live: int | None = None,
    now_live_changed: bool = True,
    label: str | None = None,
    force_retired: bool = False,
) -> str:
    """Render one receipt — §6.3's pinned clause order, in ONE place.

    ⛔ THE ORDER IS THE CONTRACT: ``retired`` · ``added`` · ``N already present``
    · ``N couplings removed`` · ``N couplings added`` · ``N mitigations lost`` ·
    ``N pairs skipped`` · ``now N live`` · the label. Every clause whose count is
    zero is omitted WHOLE — count and noun together, never the noun alone.

    The two exceptions, both stated by §6.3 rather than discovered here:

    * the create form is its own shape (``set created · N member(s) · <charge> ·
      <word> · [N couplings added]``) and carries NO ``now N live`` and no label;
    * a ``retire`` that retires nothing emits ``retired 0`` ALONE (that is what
      ``force_retired`` is for, since a zero count is otherwise omitted), and
      appends ``now 0 live`` only when the addressed set ends drained.
    """
    # ⛔ ONE clause PER REASON (§6.3 pins `N pairs skipped`). Each refused pair is
    # discovered one at a time, so the callers hand us one entry per PAIR; two
    # pairs skipped for the same cause must render `2 pairs skipped · <reason>`,
    # never two `1 pair skipped` clauses — that would be a third shape the design
    # does not list, and it would report the count wrong.
    skipped = _aggregate_skips(skipped)
    parts: list[str] = []
    if marker:
        parts.append(marker)
    if create is not None:
        members, charge, word = create
        parts.append(f"{members} {_plural(members, 'member')}")
        parts.append(charge.lower())
        parts.append(word)
        if couplings_added:
            parts.append(f"{couplings_added} couplings added")
        for count, reason in skipped or ():
            parts.append(_skip_clause(count, reason, combined=False))
        return " · ".join(parts)
    counts = 0
    if force_retired:
        parts.append("retired 0")
        counts += 1
    elif retired:
        parts.append(f"retired {retired}")
        counts += 1
    if added:
        parts.append(f"added {added}")
        counts += 1
    if already:
        parts.append(f"{already} already present")
        counts += 1
    if removed:
        parts.append(f"{removed} couplings removed")
        counts += 1
    if couplings_added:
        parts.append(f"{couplings_added} couplings added")
        counts += 1
    if mitigations:
        parts.append(f"{mitigations} {_plural(mitigations, 'mitigation')} lost")
        counts += 1
    for count, reason in skipped or ():
        # Two shapes, both pinned by §6.3: combined (`N pairs skipped (<reason>)`)
        # when the receipt already carries counts, standalone
        # (`N pairs skipped · <reason>`) when the skip IS the receipt — which is
        # exactly what a currency write that only skipped produces.
        parts.append(_skip_clause(count, reason, combined=bool(counts)))
    if now_live is not None and now_live_changed:
        parts.append(f"now {now_live} live")
    if label:
        parts.append(label)
    return " · ".join(parts)


def _skip_clause(count: int, reason: str, *, combined: bool) -> str:
    """One skip clause in the shape the receipt it joins requires (§6.3).

    ``N pairs skipped · <reason>`` standalone; ``N pairs skipped (<reason>)``
    combined with counts on the same currency write. Singular is
    ``1 pair skipped``.
    """
    noun = _plural(count, "pair")
    head = f"{count} {noun} skipped"
    return f"{head} ({reason})" if combined else f"{head} · {reason}"


# ── the write path (§6) ─────────────────────────────────────────────────────

@dataclass
class WriteTarget:
    """Where a write lands: an existing set, or the (source, word) to mint."""

    set_id: str | None
    source: str
    word: str
    charge: str
    state: SetState | None


def _set_id(sdk) -> str:
    return SET_ID_PREFIX + sdk._ulid()[-8:].lower()


def _label_for(verb: str, node: NodeInfo | None) -> str:
    """``<participle> <display>`` — the operation label, last in a receipt."""
    return f"{verb} {node.display if node else '?'}"


def _op_label(verb: str, node_id: str) -> str:
    """``<participle> <entity>`` where the entity is the id prefixed by its label.

    §6.3's examples use a bare display for a set write (``promoting
    product:zep`` names an ID). The id is the CANONICAL identity the lifecycle
    doors act on (a caller's ``eventId`` alias is canonicalized first, #16919),
    so the currency, merge and delete receipts all name the same entity by the
    same id.
    """
    return f"{verb} {node_id}"


# The present participles §6.3/§9 pin for a currency write's label.
LABEL_PROMOTE = "promoting"
LABEL_DEPRECATE = "deprecating"
LABEL_INVALIDATE = "invalidating"
LABEL_RETRACT = "retracting"
LABEL_ARCHIVE = "archiving"
LABEL_SUPERSEDE = "superseding"
LABEL_DELETE = "deleting"
LABEL_MERGE = "merging into"


def _resolve_reference(proj, token: str) -> tuple[str | None, bool]:
    """Resolve an entity reference (id OR name) to ONE id.

    Returns ``(id, ambiguous)``. ``(None, False)`` = nothing matched;
    ``(None, True)`` = two or more live carriers matched — ``member unresolved``
    covers both (``<name>`` matched 0 or 2+ entities).

    ⛔ NOT ``entity_identity.resolve_entity_id``, and that is not a shortcut: that
    resolver is scoped to ``_IDENTITY_LABELS`` — ``("Object", "Subject")`` — the
    two labels that carry a ``name`` natural key. A choice set's members are
    routinely ``:Point`` claims, and its source is routinely an ``:Event`` decision,
    so it is the WRONG key space: routing through it answered ``source unresolved``
    for a perfectly good Point id (measured). The same rule is kept — exact id
    first, then a NAME over CURRENT holders, exactly one wins, two or more refuse —
    over the four epistemic labels and their own text properties.
    """
    from .live import EPISTEMIC_LABELS

    if not isinstance(token, str) or not token.strip():
        return None, False
    value = token.strip()
    # 1. an exact ID is unambiguous even when its carrier is terminal.
    by_id = read_nodes(proj, [value])
    if value in by_id:
        return by_id[value].id, False
    # 2. a NAME over current holders — `name` for an Object/Subject, `content`
    #    for a Point claim, `subject` for an Event.
    holders: dict[str, NodeInfo] = {}
    for label in EPISTEMIC_LABELS:
        id_expr = "coalesce(n.id, n.eventId)" if label == "Event" else "n.id"
        rows = proj.g.query(
            f"MATCH (n:{label}) "
            "WHERE toLower(coalesce(n.name, '')) = toLower($v) "
            "OR toLower(coalesce(n.content, '')) = toLower($v) "
            "OR toLower(coalesce(n.subject, '')) = toLower($v) "
            f"RETURN {id_expr}, properties(n)",
            params={"v": value},
        ).result_set
        for node_id, props in rows or []:
            if not node_id:
                continue
            node = NodeInfo(id=str(node_id), labels=(label,),
                            props=dict(props or {}))
            if _currency(node)[0]:
                holders.setdefault(node.id, node)
    if len(holders) > 1:
        return None, True
    if holders:
        return next(iter(holders)), False
    for source_holders in (
            _record_name_holders(proj, value),
            _jsonl_name_holders(proj, value),
    ):
        for node_id, node in source_holders.items():
            if _currency(node)[0]:
                holders.setdefault(node_id, node)
    if len(holders) > 1:
        return None, True
    if holders:
        return next(iter(holders)), False
    return None, False


def _resolve_anchor(proj) -> tuple[str | None, str | None]:
    """The seeded organisation anchor — ``(id, refusal)``.

    §7.1/§7.3: omitting ``source`` resolves the SEEDED ORGANISATION ANCHOR, and
    ``anchor absent`` is the refusal when none exists. Omission is not absence, so
    the two never fire on one call.

    The anchor is the onboarding seed's Subject (``subjectKind`` organization).
    Two anchors with DIFFERENT names are reported as ``anchor ambiguous`` with both
    names; two whose names collide are reported with their ids, which is the only
    thing that distinguishes them (§7.6).
    """
    from .onboarding import seed as _seed

    rows = proj.g.query(
        "MATCH (s:Subject) WHERE toLower(coalesce(s.subjectKind, '')) "
        "CONTAINS $kind RETURN s.id, properties(s)",
        params={"kind": _seed.ORG_ANCHOR_KIND},
    ).result_set
    anchors = [(str(r[0]), dict(r[1] or {})) for r in rows or [] if r and r[0]]
    if not anchors:
        _seen_anchor_ids = set()
        for extra_anchors in (
                _record_anchors(proj, _seed.ORG_ANCHOR_KIND),
                _jsonl_anchors(proj, _seed.ORG_ANCHOR_KIND),
        ):
            for anchor_id, props in extra_anchors:
                if anchor_id not in _seen_anchor_ids:
                    _seen_anchor_ids.add(anchor_id)
                    anchors.append((anchor_id, props))
    if not anchors:
        return None, _refusal(
            REFUSAL_ANCHOR_ABSENT,
            "no organisation anchor is recorded, and `source` was omitted",
            "run the two-prompt onboarding seed so `source` can default to us")
    if len(anchors) == 1:
        return anchors[0][0], None
    names = [str(props.get("name") or "").strip() for _id, props in anchors]
    if len(set(n.lower() for n in names)) == len(names):
        shown = ", ".join(n or "<unnamed>" for n in names)
        repair = ("say which is us — by name (`source=<name>`)")
    else:
        shown = ", ".join(f"{name or '<unnamed>'} ({node_id})"
                          for (node_id, _p), name in zip(anchors, names,
                                                         strict=True))
        repair = ("say which is us — by id, because the names are identical "
                  "(`source=<id>`)")
    return None, _refusal(
        REFUSAL_ANCHOR_AMBIGUOUS,
        f"{len(anchors)} organisation anchors are recorded: {shown}",
        repair)


def _grammar_refusal(bucket: str, charge: str, word: str,
                     node: NodeInfo | None) -> str | None:
    """§3's closed table, as a refusal or ``None``.

    ``market source charged`` is its own state (the word's derived charge is not
    ``none`` and the source is a market); every OTHER mismatch is ``word not
    permitted for this source``. The two never fire on one call.
    """
    permitted = PERMITTED[bucket]
    if (charge, word) in permitted:
        return None
    kind = (node.kind if node else "") or bucket
    if bucket == MARKET and charge != NONE_CHARGE:
        return _refusal(
            REFUSAL_MARKET_CHARGED,
            f"{word!r} derives charge {charge!r} and the source is a market "
            f"({kind}) — a market carries no stored belief",
            "record the market with `none` (word `participants`); to assert "
            "exclusion among its participants, source a `NAND` set at your "
            "product")
    allowed = ", ".join(sorted(f"{w} ({c})" for c, w in permitted))
    return _refusal(
        REFUSAL_WORD_NOT_PERMITTED,
        f"{word!r} is not permitted for a {kind!r} source — the permitted "
        f"combinations there are {allowed}",
        "use a permitted word for this source")


def _words_by_set(sets: dict[str, SetState]) -> dict[str, list[str]]:
    """``{operator_id: [setIds]}`` — which set(s) the journal owns an operator for."""
    out: dict[str, list[str]] = {}
    for state in sets.values():
        for oid in state.inventory:
            out.setdefault(oid, []).append(state.set_id)
    return out


def _pairs_for_charge(charge: str, source: str,
                      members: list[str]) -> list[tuple[str, str]]:
    """The pairs a charge prices over ``members`` (§6.1).

    ``source↔member`` for every charged set, **plus** ``member↔member`` for
    ``NAND`` only. An ``IMPL`` set prices the source against each member and never
    prices members against each other, so `hasPart` does not make features support
    one another. A set of n members is therefore ``n + C(n,2)`` for ``NAND`` and
    ``n`` for ``IMPL`` — and every pair is written as a 2-INPUT operator, so the
    engine's n-ary star never appears (§4).
    """
    if charge == NONE_CHARGE:
        return []
    pairs = [(source, m) for m in members]
    if charge == "NAND":
        for i, a in enumerate(members):
            for b in members[i + 1:]:
                pairs.append((a, b))
    return pairs


def _priced_pairs_of_operator(proj, op_ids: Iterable[str]) -> dict[str, list[tuple[str, str]]]:
    """``{operator_id: [pairs it prices]}`` for the journal's own operators."""
    from .ep import TortoiseEP

    wanted = [i for i in dict.fromkeys(op_ids) if i]
    out: dict[str, list[tuple[str, str]]] = {}
    if not wanted:
        return out
    _ro = getattr(proj.g, "ro_query", proj.g.query)
    rows = _ro(
        "MATCH (o:Point) WHERE o.id IN $ids AND o.op_type IS NOT NULL "
        "OPTIONAL MATCH (o)-[r:IMPL|NAND]->(p) "
        "RETURN o.id, o.op_type, o.direction, "
        "collect(coalesce(p.id, p.eventId)), collect(r.idx)",
        params={"ids": wanted},
    ).result_set
    for op_id, op_type, direction, endpoints, idxs in rows or []:
        if not op_id:
            continue
        ids = [str(e) for e in (endpoints or []) if e]
        if not ids:
            out[str(op_id)] = []
            continue
        from .live import direction_flows

        fwd, bwd = direction_flows(direction)
        # The operator edge list is (source at idx 0, targets after) when idx is
        # recoverable; without idx the endpoint order the driver returned is the
        # best available and is only used for a 2-input operator, where the pair
        # is unordered anyway.
        ordered = ids
        if idxs and len(idxs) == len(ids) and all(i is not None for i in idxs):
            ordered = [e for _i, e in sorted(zip(idxs, ids, strict=True),
                                             key=lambda t: t[0])]
        out[str(op_id)] = [
            tuple(p) for p in TortoiseEP._factor_pairs(
                str(op_type or ""), ordered, bool(fwd and bwd))
        ]
    # Eviction can leave just one input in the cache. The same record
    # overlay used by EP holds both inputs in slot order, including for
    # newly committed operators whose first membership snapshot is due.
    missing = [oid for oid in wanted if not out.get(oid)]
    provider = getattr(proj, "_record_overlay_provider", None)
    if missing and callable(provider):
        operators = (provider(missing) or {}).get("operators", {})
        for oid in missing:
            edges = operators.get(oid, {}).get("edges", ())
            if len(edges) == 2:
                out[oid] = [(edges[0]["tgt"], edges[1]["tgt"])]
    return out


def _claim_classes(proj, ids: Iterable[str]) -> dict[str, set[str]]:
    """``{id: {"asserted"|"derived"}}`` for the :Point endpoints among ``ids``.

    ``claimClass`` is a ``:Point`` property, so a ``:Subject``/``:Object``/
    ``:Event`` endpoint is not a claim and carries no class — reading its absence
    as "asserted" would refuse a derived point wired to an Object, a shape #7902
    made writable (#2351). Only ``:Point`` rows participate.
    """
    wanted = [i for i in dict.fromkeys(ids) if i]
    if not wanted:
        return {}
    rows = proj.g.query(
        "MATCH (n:Point) WHERE n.id IN $ids "
        "RETURN n.id, coalesce(n.claimClass, 'asserted')",
        params={"ids": wanted},
    ).result_set
    out: dict[str, set[str]] = {}
    for node_id, cls in rows or []:
        if node_id:
            out.setdefault(str(node_id), set()).add(str(cls))
    return out


def _epistemic_label(node: NodeInfo | None) -> str | None:
    """The node's epistemic label, matching ``sdk._probe_operator_endpoints``."""
    from .live import EPISTEMIC_LABELS

    if node is None:
        return None
    for label in node.labels:
        if label in EPISTEMIC_LABELS:
            return label
    return None


def _claim_pair_refusal(pair, charge, nodes, classes=None):
    """Use stored provenance when present, including on dedup hits. Mint
    tokens and cold record-only Points have only the planned node to consult.
    """
    from . import claim_class as _claim_class

    a, b = pair
    if classes is None:
        classes = {}
    for key in pair:
        node = (nodes or {}).get(key)
        if key not in classes and node and "Point" in node.labels:
            classes[key] = {_claim_class.normalize(node.props.get(_claim_class.PROP))}
    # #2351 — a DERIVED claim may not be coupled to an ASSERTED one on a flowing
    # leg. Asked with the actual direction this writer uses (`<-` for coherence /
    # hasPart so asserted -> derived is permitted; `<->` for mutuallyExclusive).
    if _claim_class.direction_blocks_create(
            _word_direction("", charge), classes.get(a), classes.get(b)):
        return (
            _refusal(
                REFUSAL_DERIVED_OVER_ASSERTED,
                f"one end of {[a, b]} is a derived claim and the other an "
                f"asserted one, on a flowing leg (#2351)",
                "couple it to an object or an asserted claim instead — a derived "
                "claim cannot bear a set coupling"),
            "a derived claim cannot be coupled to an asserted one (#2351)",
        )
    return None


def _pair_refusal(sdk, proj, pair: tuple[str, str], charge: str,
                  own_operator_ids: set[str],
                  sets: dict[str, SetState],
                  *,
                  word: str = "",
                  nodes: dict[str, NodeInfo] | None = None
                  ) -> tuple[str, str] | None:
    """The pre-flight for ONE pair — ``(refusal, skip_reason)``, or ``None``.

    The reader is the engine's SHARED one (``_mechanism_pair_conflicts``, the
    judgement ``ingest`` runs as Phase-1 validation): the population is
    ``operators AND direct_edge findings``, because the engine raises on a bare
    ``IMPL``/``NAND`` edge too. This set's own operators are subtracted by their
    JOURNAL-RECORDED ids, which is the only mapping that distinguishes two sets
    pricing one pair.

    ⛔ It is the COMPLETE set of raises: a create-time refusal added later must be
    added here, or the "nothing is touched" guarantee is false.

    TWO renderings of ONE judgement, returned together because §6.3 pins both and
    they are not the same sentence: a refusal is a three-part reply (state · what
    failed · what to do), while a SKIP is a count plus a short REASON
    (``already priced by Tortoise · competesWith (cs_7f2)``, ``carries a bare NAND
    edge``, ``priced by operator pt_9a1 (no set)``, ``a derived claim cannot be
    coupled to an asserted one (#2351)``). Deriving the reason from the refusal's
    body produced a sentence where the design pins a phrase.
    """
    from .enforcement import emit_violation
    from .kind_pair_binding import (
        extract_kind_from_props,
        kind_pair_verdict,
        resolve_kind_pair_severity,
    )
    from .live import EPISTEMIC_LABELS
    from .sdk import _mechanism_pair_conflicts, is_constraint_provenance_label

    a, b = pair
    # A Phase-1 mint token has no stored edges. Keep it in the
    # in-memory kind checks, but never query the graph with a local ref.
    stored = [key for key in pair if isinstance(key, str)]
    findings = _mechanism_pair_conflicts(proj, [(a, b)], charge) if len(stored) == 2 else []
    for kind, other, shared, operator_id in findings:
        if kind == "operator" and operator_id in own_operator_ids:
            # This set's own operator: the same mechanism on the same pair is
            # written again (§6.1's accepted double-price), never refused.
            continue
        if kind == "direct_edge":
            return (
                _refusal(
                    REFUSAL_BARE_EDGE,
                    f"{shared} carries a bare {other} edge of a different type "
                    f"(written by `link_entities`, no set)",
                    "remove the direct edge first, then record the claim in a "
                    "set if you still want it coupled"),
                f"carries a bare {other} edge",
            )
        owning = [sid for sid in _words_by_set(sets).get(operator_id, [])
                  if sid]
        if owning:
            state = sets[owning[0]]
            where = (f"in set {state.source} · {state.word} ({state.set_id})")
            repair = ("when a set owns it: move the entity out of that set, or "
                      "record it there")
            reason = (f"already priced by {state.source} · {state.word} "
                      f"({state.set_id})")
        else:
            where = f"by operator {operator_id} (no set)"
            repair = ("when no set owns it: delete that operator, or keep the "
                      "claim and do not couple the pair")
            reason = f"priced by operator {operator_id} (no set)"
        return (
            _refusal(
                REFUSAL_PAIR_PRICED,
                f"{shared} already carries a different mechanism {other} {where}",
                repair),
            reason,
        )
    refusal = _claim_pair_refusal(pair, charge, nodes, _claim_classes(proj, stored))
    if refusal:
        return refusal
    # #11656 / #15195 — mirror `sdk._create_operator`'s endpoint-kind binding
    # gate BEFORE any journal row or `hasMember` edge is written. Uses full
    # namespaced kinds from `extract_kind_from_props`, never `NodeInfo.kind`.
    if word and not is_constraint_provenance_label(charge, word):
        pair_nodes = dict(nodes) if nodes is not None else {}
        missing_nodes = [nid for nid in (a, b) if nid not in pair_nodes]
        if missing_nodes:
            pair_nodes.update(read_nodes(proj, missing_nodes))
        still_missing = [nid for nid in (a, b) if nid not in pair_nodes]
        if still_missing and hasattr(sdk, "_lookup_nodes_in_record"):
            for rid, (rlabel, rprops) in sdk._lookup_nodes_in_record(
                    still_missing, labels=tuple(EPISTEMIC_LABELS)).items():
                pair_nodes.setdefault(
                    str(rid),
                    NodeInfo(id=str(rid), labels=(rlabel,),
                             props=dict(rprops or {})),
                )
        node_a = pair_nodes.get(a)
        node_b = pair_nodes.get(b)
        from_kind = extract_kind_from_props(node_a.props) if node_a else None
        to_kind = extract_kind_from_props(node_b.props) if node_b else None
        bound_ns = (
            proj.get_installed_pack_namespaces()
            if hasattr(proj, "get_installed_pack_namespaces") else None
        )
        verdict = kind_pair_verdict(
            predicate=word,
            from_kind=from_kind,
            to_kind=to_kind,
            from_label=_epistemic_label(node_a),
            to_label=_epistemic_label(node_b),
            bound_ns=bound_ns,
            direction=_word_direction(word, charge),
            surface=f"choice_sets({charge})",
        )
        if verdict.verdict == "mismatch":
            emit_violation(
                code="kind_pair_mismatch",
                relation=verdict.predicate,
                detail=verdict.message,
            )
            if resolve_kind_pair_severity(
                    verdict.predicate, bound_ns=bound_ns) == "block":
                if verdict.alternatives:
                    alts = ", ".join(verdict.alternatives)
                    repair = (
                        f"use a declared relation for these kinds ({alts}), "
                        f"record neutral membership with `word='hasMember'`, "
                        f"or use endpoints whose kinds match {word!r}"
                    )
                else:
                    repair = (
                        f"record neutral membership with `word='hasMember'`, "
                        f"or use endpoints whose kinds match {word!r}"
                    )
                return (
                    _refusal(REFUSAL_KIND_PAIR, verdict.message, repair),
                    f"{word} not permitted for {verdict.from_kind} -> "
                    f"{verdict.to_kind}",
                )
    return None


def _word_direction(word: str, charge: str) -> str:
    """Flow direction for a choice-set pair operator.

    - ``hasPart`` (``coherence``): ``<-`` so part loss flows part → whole
      (ONTOLOGY §8, #12067/#15195) without pulling parts down or inflating whole.
    - ``mutuallyExclusive`` (``NAND``): ``<->`` mutual competition.
    """
    if charge == "coherence" or word == "hasPart":
        return "<-"
    return "<->"


def _create_pair_operator(sdk, pair: tuple[str, str], charge: str,
                          word: str, *, promote_source: bool = True) -> str | None:
    """Create one 2-input operator for a priced pair; ``None`` if it did not land.

    The label is the SET'S WORD (§6.1): a declared predicate raises no
    ``undeclared_relation`` warning, and any non-null label defeats the ingest
    door's ``o.label IS NULL`` exact-hit, so a second set cannot silently reuse
    the first set's operator. Two sets with the SAME charge over the same pair
    therefore price it twice — bounded, visible in the coupling count, and what
    keeps deletion scoped to the set that created each operator.
    """
    created = sdk._create_operator(
        charge, pair[0], [pair[1]], label=word, promote_source=promote_source,
        direction=_word_direction(word, charge))
    if not created:
        return None
    return str(created.get("id") or "") or None


# ── the pair PROJECTION, shared by the currency hook and the #15389 preview ──
#
# ⛔ ONE HOME FOR THE STALE-PAIR QUESTION. `rederive_for_currency` deletes "the
# pairs the fold no longer produces", and #15389's preview must name EXACTLY the
# couplings that write will delete — #15195's verification row says the preview's
# count and the deletions performed must agree, or the preview is decorative.
# Two copies of this arithmetic would drift silently in the safe-looking
# direction (a preview that under-counts), so the hook and the preview call the
# same three helpers below.

def desired_pairs(state: SetState, members: list[str]) -> list[tuple[str, str]]:
    """The pairs this set prices over ``members`` (§6.1) — its projection."""
    return _pairs_for_charge(state.charge, state.source, members)


def owned_pair_index(proj, state: SetState) -> dict[frozenset, list[str]]:
    """``{pair: [operator ids]}`` over the operators THIS SET owns.

    Restricted to the journal's own ids (never a shape read over the endpoints):
    a peer set over the same pair carries the same label and mechanism, so a
    shape read would let one set's DIFF delete the other's coupling.
    """
    index: dict[frozenset, list[str]] = {}
    for op_id, pairs in _priced_pairs_of_operator(proj, state.inventory).items():
        for pair in pairs:
            index.setdefault(frozenset(pair), []).append(op_id)
    return index


def stale_operators(desired: list[tuple[str, str]],
                    owned: dict[frozenset, list[str]]) -> list[str]:
    """The owned operators the projection no longer produces — the DIFF's delete half."""
    wanted = {frozenset(p) for p in desired}
    return sorted({op_id for pair, op_ids in owned.items()
                   if pair not in wanted for op_id in op_ids})


def _mitigations_of(proj, operator_ids: Iterable[str]) -> set[str]:
    """Distinct mitigation Points reached FROM these operators (§6.2).

    The shape is ``(operator)-[:mitigated_by]->(mitigation)`` — the operator is
    the SOURCE — and "mitigations lost" counts each DISTINCT mitigation once, so
    one damping two deleted operators counts once.
    """
    wanted = [i for i in dict.fromkeys(operator_ids) if i]
    if not wanted:
        return set()
    rows = proj.g.query(
        "MATCH (o:Point)-[:mitigated_by]->(m:Point) WHERE o.id IN $ids "
        "RETURN DISTINCT m.id",
        params={"ids": wanted},
    ).result_set
    return {str(r[0]) for r in rows or [] if r and r[0]}


def _delete_operators(sdk, operator_ids: Iterable[str]) -> tuple[int, int]:
    """Delete these operators; ``(count removed, distinct mitigations lost)``."""
    wanted = [i for i in dict.fromkeys(operator_ids) if i]
    if not wanted:
        return 0, 0
    proj = sdk._get_proj()
    mitigations = _mitigations_of(proj, wanted)
    removed = 0
    for op_id in wanted:
        if sdk._delete_point(op_id):
            removed += 1
    return removed, len(mitigations)


def _snapshot_members(proj, source: str, members: list[str], charge: str,
                      owned: Iterable[str]) -> dict[str, list[str]]:
    """Which of THIS SET'S operators are incident to each member (§6.4).

    Read from the PAIR SHAPE **restricted to the ids the journal already owns plus
    the ones this call minted** — never from every operator over these endpoints.
    A peer set over the same pair carries the same label and the same mechanism,
    so a read by shape alone could attribute the peer's operator to this set; the
    owned-id restriction is the only thing that keeps the mapping per-set, which
    is what makes deleting one set's pairs leave the peer's coupling live.

    A ``member↔member`` pair is attributed to BOTH ends: the union is what makes
    the 5-member retirement's ``5 removed`` correct (1 source pair + 4 incident
    member pairs).
    """
    out: dict[str, list[str]] = {m: [] for m in members}
    if charge == NONE_CHARGE or not members:
        return out
    pairs = _pairs_for_charge(charge, source, members)
    by_pair: dict[frozenset, str] = {}
    for op_id, priced in _priced_pairs_of_operator(proj, owned).items():
        for pair in priced:
            by_pair.setdefault(frozenset(pair), op_id)
    for pair in pairs:
        op_id = by_pair.get(frozenset(pair))
        if op_id is None:
            continue
        a, b = pair
        if a == source:
            if b in out:
                out[b].append(op_id)
            continue
        for end in (a, b):
            if end in out:
                out[end].append(op_id)
    return out


# ── the write path ─────────────────────────────────────────────────────────

def _existing_sets_for(sets: dict[str, SetState], source: str,
                       word: str) -> list[SetState]:
    """Every set with this ``(source, word)`` and ≥1 live member (§6.4)."""
    return [s for s in sets.values()
            if s.source == source and s.word == word and s.live]


def _resolvable(proj, states: Iterable[SetState]) -> list[SetState]:
    """Filter to sets passing BOTH arms of §6.1's resolvability predicate."""
    candidates = [s for s in states if s.live]
    if not candidates:
        return []
    edges = _source_edge_ids(proj, [s.source for s in candidates])
    return [s for s in candidates if s.source in edges]


def _rollback_member_edges(sdk, proj, source: str, members: list[str]) -> None:
    """Best-effort undo of carrier edges written before a later member failed."""
    for member in members:
        src_node = read_nodes(proj, [source]).get(source)
        tgt_node = read_nodes(proj, [member]).get(member)
        src_label = (src_node.labels[0]
                     if src_node and src_node.labels else None)
        tgt_label = (tgt_node.labels[0]
                     if tgt_node and tgt_node.labels else None)
        with contextlib.suppress(Exception):
            sdk._emit_event(
                "DirectEdgeDeleted",
                id=f"{source}->{member}:hasMember",
                src=source, tgt=member, edge_type="hasMember",
                source_label=src_label, target_label=tgt_label,
                write_sink=[],
            )
        with contextlib.suppress(Exception):
            if src_label and tgt_label:
                proj.g.query(
                    f"MATCH (a:{src_label})-[r:hasMember]->"
                    f"(b:{tgt_label}) "
                    "WHERE (a.id = $s OR a.eventId = $s OR a.url = $s) "
                    "AND (b.id = $t OR b.eventId = $t OR b.url = $t) "
                    "DELETE r",
                    params={"s": source, "t": member},
                )
            else:
                proj.g.query(
                    "MATCH (a)-[r:hasMember]->(b) "
                    "WHERE (a.id = $s OR a.eventId = $s OR a.url = $s) "
                    "AND (b.id = $t OR b.eventId = $t OR b.url = $t) "
                    "DELETE r",
                    params={"s": source, "t": member},
                )


def _member_edge_preexists(sdk, proj, source: str, member: str) -> bool:
    """Whether a ``hasMember`` carrier edge already exists before this write."""
    try:
        rows = proj.g.ro_query(
            "MATCH (s)-[:hasMember]->(m) "
            "WHERE coalesce(s.id, s.eventId) = $s "
            "AND coalesce(m.id, m.eventId) = $m "
            "RETURN count(*) > 0",
            params={"s": source, "m": member},
        ).result_set
        if rows and rows[0] and rows[0][0]:
            return True
    except Exception:  # noqa: BLE001, RUF100
        pass
    checker = getattr(sdk, "_has_edge_in_record", None)
    if callable(checker):
        try:
            if checker(source, member, "hasMember"):
                return True
        except Exception:  # noqa: BLE001, RUF100
            pass
    return False


def _write_member_edges(sdk, proj, state: SetState, members: list[str], *,
                        binding: dict | None = None, replay: bool = False,
                        ) -> list[str]:
    """Write and stamp the requested carriers before publishing a binding."""
    written: list[str] = []
    carrier_token = binding["carrierToken"] if binding else None
    unprojected: list[str] = []
    try:
        for member in members:
            was_live = member in state.live
            if was_live and (not carrier_token or replay):
                continue
            _preexisting = _member_edge_preexists(sdk, proj, state.source, member)
            # Each new binding journals its token even on a shared edge.
            # Retries must never restore a lost token to an existing edge.
            token = carrier_token if not replay or not _preexisting else None
            projected: list[bool] = []
            if not sdk._create_structural_edge_with_denial(
                    state.source, member, "hasMember", carrier_token=token,
                    projected_sink=projected if token else None):
                raise RuntimeError(
                    f"hasMember edge {state.source}->{member} did not land "
                    "in the cache or the truth store")
            if not _preexisting:
                written.append(member)
            if projected == [False]:
                unprojected.append(member)
    except BaseException:
        if written:
            _rollback_member_edges(sdk, proj, state.source, written)
        raise
    if binding and not replay and unprojected:
        binding["unprojectedMembers"] = sorted(unprojected)
        if sdk._pg_record_scope() is not None:
            binding["partialPeriod"] = _partial_period(proj)
    return written


def _write_membership(sdk, proj, state: SetState, members: list[str], *,
                      initial_snapshots: Mapping[str, list[str]] | None = None,
                      readd: set[str] | frozenset[str] = frozenset(),
                      edges_written: bool = False,
                      committed_members: list[str] | None = None,
                      ) -> tuple[int, int, list[str]]:
    """Write the edges + journal rows for these members.

    Returns ``(added, already_present, newly_added_member_ids)``. Each member
    has one carrier edge, shared across batch bindings.
    """
    if not edges_written:
        _write_member_edges(sdk, proj, state, members)
    added: list[str] = []
    already = 0
    for member in members:
        was_live = member in state.live
        if was_live and member not in readd:
            already += 1
            continue
        if initial_snapshots is not None:
            ids = list(initial_snapshots.get(member, ()))
        else:
            ids = list(state.live.get(member, ()) or ())
        _emit_journal(sdk, MEMBER_ADDED, state.set_id, member=member,
                      operator_ids=ids)
        if committed_members is not None:
            committed_members.append(member)
        state.live[member] = ids
        state.retired.discard(member)
        added.append(member)
    return len(added), already, added


def _missing_pairs(
    desired: Iterable[tuple[str, str]],
    have: Iterable[frozenset],
) -> list[tuple[str, str]]:
    """Pairs in ``desired`` not yet present in ``have``, deduped in order."""
    seen = set(have)
    missing: list[tuple[str, str]] = []
    for pair in desired:
        key = frozenset(pair)
        if key in seen:
            continue
        seen.add(key)
        missing.append(pair)
    return missing


def _mint_missing_pairs(
    sdk,
    charge: str,
    word: str,
    pairs: Iterable[tuple[str, str]],
    *, promote_source: bool = True,
) -> tuple[int, list[str]]:
    """Mint each missing pair operator, rolling back partial mints on failure."""
    created: list[str] = []
    try:
        for pair in pairs:
            op_id = _create_pair_operator(sdk, pair, charge, word, promote_source=promote_source)
            if op_id:
                created.append(op_id)
    except BaseException:
        if created:
            _delete_operators(sdk, created)
        raise
    return len(created), created


def _record_snapshots(sdk, proj, state: SetState,
                      members: Iterable[str] | None = None,
                      extra_ops: Iterable[str] = (),
                      exclude_ops: Iterable[str] = (),
                      binding: dict | None = None) -> None:
    """Re-record ``memberAdded`` for these members with their CURRENT ids.

    §6.4: a write that creates ZERO new pairs still re-records the unmodified
    snapshot — last-wins replaces snapshot with snapshot, which is what makes the
    journal idempotent and keeps the union from naming a deleted operator.

    ``extra_ops`` carries the ids this call just minted: ``state.inventory`` is
    derived FROM the snapshots, so it does not yet know them. ``exclude_ops``
    removes prior operators scheduled for deletion in the same ``merge`` so a
    surviving member's snapshot never retains a soon-to-be-deleted id.
    """
    live = [m for m in (state.live if members is None else members) if m]
    if not live:
        return
    excluded = set(exclude_ops)
    owned = [
        oid for oid in dict.fromkeys(list(state.inventory) + list(extra_ops))
        if oid not in excluded
    ]
    snapshots = _snapshot_members(proj, state.source, list(state.live),
                                  state.charge, owned)
    # One existing snapshot carries the whole request, preserving member
    # order and duplicates without adding a journal row.
    for member in live:
        ids = snapshots.get(member, [])
        state.live[member] = ids
        _emit_journal(sdk, MEMBER_ADDED, state.set_id, member=member,
                      operator_ids=ids, **({"choiceBinding": binding} if binding else {}))
        binding = None


def set_write(sdk, **kwargs) -> dict:
    """The ``set`` verb's ONE entry point (§6) — mint-or-find's process lock.

    ⛔ MINT-OR-FIND IS A LOCK, KEYED BY NOTHING: the design asks for "a
    resolve-or-mint lock keyed on ``(sourceId, word)`` — the shape
    ``entity_identity`` already uses — so two simultaneous appends cannot mint two
    sets". One RE-ENTRANT process lock is the honest implementation of that shape
    here: the whole write (fold → resolve → pre-flight → records) must be atomic or
    the second writer folds a journal that does not yet contain the first writer's
    ``setCreated``, mints a second id for one ``(source, word)``, and the ambiguity
    refusal fires on the NEXT call over a graph that was never simultaneous in any
    user-visible sense.

    ⚠️ STATED RESIDUAL, not a guarantee: the lock is PER-PROCESS, so a
    cross-process race can still mint a duplicate. The duplicate is then VISIBLE as
    two live sets sharing ``(source, word)``, mint-or-find REFUSES naming both ids,
    and the repair is ``retire`` addressed by ``set`` with the member ids the
    refusal printed.
    """
    with _WRITE_LOCK:
        return _set_write(sdk, **kwargs)


def _with_echo(result: dict, echo: dict) -> dict:
    """Attach the synonym echo to a successful reply.

    ⛔ A refused write keeps its refusal SHAPE untouched: the echo describes a word
    we normalised, and a refusal has no stored word to describe.
    """
    if echo and isinstance(result, dict) and result.get("ok"):
        return {**result, **echo}
    return result


def _set_write(sdk, *, operation: str = "add", word: str | None = None,
              source: str | None = None, members: list[str] | None = None,
              retire: list[str] | None = None,
              set_id: str | None = None, promote_source: bool = True,
              batch_key: tuple[str, int] | None = None,
              fresh_positions: tuple[int, ...] = ()) -> dict:
    """The ``set`` verb (§6). One function, so the MCP layer can call it later.

    Returns ``{"ok": bool, "receipt": str}``. A refusal is a VALUE, not an
    exception: the fifteen states are replies (§7.6), and a caller that branches
    on an exception cannot render one. A SCHEMA usage error raises
    :class:`SchemaUsageError` — §7.1 pins those as emitting no refusal text at all.
    """
    if operation not in ("add", "retire", "merge"):
        raise SchemaUsageError(
            f"`operation` must be one of 'add', 'retire', 'merge'; got "
            f"{operation!r}")
    if set_id is not None and operation != "retire":
        # §7.1: `set` on `add`/`merge` is a schema usage error — the parameter is
        # not accepted for those operations, and mint-or-find is what refuses an
        # ambiguous (source, word) there.
        raise SchemaUsageError(
            f"`set` is not accepted on operation={operation!r}: mint-or-find "
            f"resolves the set by `(source, word)`. Pass `set` only on "
            f"operation='retire'")
    if operation in ("add", "merge") and not members:
        # An empty list names nothing to do — a schema usage error, never a
        # silent no-op that could litter the journal with a drained set.
        raise SchemaUsageError(
            f"`members: []` is a usage error: operation={operation!r} names "
            f"nothing to do")
    if word is None and set_id is None:
        raise SchemaUsageError(
            f"`word` is required unless `set` is given (closed set: "
            f"{', '.join(WORDS)})")
    # ── the closed word list, its SYNONYMS and its REDIRECTS ───────────
    # A synonym is normalised to the canonical word it means and ECHOED back (AX
    # rule 1 class 2: a meaning we supply is never silent). A redirect names a
    # model that already holds the fact, and its refusal carries the call to make.
    word_echo: str | None = None
    if word is not None and word in WORD_REDIRECTS:
        raise SchemaUsageError(
            f"`{word}` is not a set word. {WORD_REDIRECTS[word]}")
    if word is not None and word in WORD_SYNONYMS:
        word_echo, word = word, WORD_SYNONYMS[word]
    if word is not None and word not in WORD_CHARGES:
        raise SchemaUsageError(
            f"unknown word {word!r} — the word list is closed: "
            f"{', '.join(WORDS)} (synonyms accepted: "
            f"{', '.join(WORD_SYNONYMS)}; `partner` and `chosen` are not words "
            f"here — see their refusal)")
    if set_id is None and not source and word is None:
        raise SchemaUsageError("`source` or `word` is required")

    # ── journal availability (§6.4, `journal unavailable`) ────────────────
    # A journal-less SDK STILL writes the graph rows (`_emit_event` gates that
    # half on `_GRAPH_EVENT_TYPES` alone), so a read in the same session would
    # work — and NOTHING replays them: after the first rebuild every set reads
    # empty, permanently. A set whose membership cannot survive a rebuild is not a
    # set, so the verb REFUSES rather than writing one, and it writes nothing at
    # all (no edge, no operator, no receipt).
    if sdk._get_event_log() is None:
        return {"ok": False, "receipt": _refusal(
            REFUSAL_JOURNAL_UNAVAILABLE,
            "this build cannot record the set's membership — no event log is "
            "armed, so nothing could survive a rebuild",
            "arm the event log (`TORTOISE_EVENT_LOG_BASE_DIR`) or use a hosted "
            "graph, then retry")}

    proj = sdk._get_proj()
    try:
        rows = read_journal(proj)
    except Exception as exc:  # a read failure is a NAMED state, not a crash
        return {"ok": False, "receipt": _refusal(
            REFUSAL_GRAPH_UNREADABLE,
            f"the graph could not be read ({type(exc).__name__}: {exc})",
            "retry; persistent = outage")}
    sets = fold_journal(rows)

    charge = WORD_CHARGES[word] if word else None
    # ⛔ THE SYNONYM ECHO rides the RESULT, not a receipt clause: the receipt grammar
    # (§6.3) is pinned, so a word change is reported beside it — the caller sees
    # which relation its spelling became without changing a single pinned string.
    _echo = {"word_echo": {"asked": word_echo, "stored": word}} if word_echo else {}

    # ── addressing ────────────────────────────────────────────────────────
    if set_id is not None:
        state = sets.get(set_id)
        if state is None or (word is not None and state.word != word):
            return {"ok": False, "receipt": _unknown_set(set_id, word)}
        if operation == "retire":
            return _with_echo(_retire(sdk, proj, state, retire, sets), _echo)
        # `set` reaches only `retire` (guarded above).
    if not source:
        anchor, refusal = _resolve_anchor(proj)
        if refusal:
            return {"ok": False, "receipt": refusal}
        source_id = anchor
    else:
        source_id, ambiguous = _resolve_reference(proj, source)
        if ambiguous:
            return {"ok": False, "receipt": _refusal(
                REFUSAL_SOURCE_UNRESOLVED,
                f"the supplied source {source!r} matched 2+ entities",
                "pass an entity id, omit `source` to use the seeded "
                "organisation anchor, or address the set with `set`")}
        if source_id is None:
            return {"ok": False, "receipt": _refusal(
                REFUSAL_SOURCE_UNRESOLVED,
                f"the supplied source {source!r} matched no entity",
                "pass an entity id, omit `source` to use the seeded "
                "organisation anchor, or address the set with `set`")}

    nodes = read_nodes(proj, [source_id])
    source_node = nodes.get(source_id)
    bucket = _bucket_of(source_node)
    refusal = _grammar_refusal(bucket, charge, word, source_node)
    if refusal:
        return {"ok": False, "receipt": refusal}

    # MINT-OR-FIND uses §6.1's TWO-ARM predicate: a set whose source carries no
    # `hasMember` edge is NOT resolvable, so the next `add` MINTS rather than
    # resurrecting a stale id. `retire` is the other rule (§7.1): it addresses a
    # `setCreated` record with live members, resolvable or not, so its own list is
    # the fold's live sets.
    live_sets = _existing_sets_for(sets, source_id, word)
    candidates = _resolvable(proj, live_sets)
    if len(candidates) > 1:
        return {"ok": False,
                "receipt": _ambiguous_set(candidates, operation)}

    if operation == "retire":
        if len(live_sets) > 1:
            return {"ok": False,
                    "receipt": _ambiguous_set(live_sets, operation)}
        if not live_sets:
            # §7.1: `unknown set or word` is the NO-RECORD state only. A set whose
            # `setCreated` record exists but whose live members are all retired is
            # the OTHER state — `retired 0` (§6.3's carve-out) — and a re-run of a
            # completed retire must reach it, or the caller is told the set does
            # not exist and has no route to discover it (a drained set is not
            # resolvable, so `browse` cannot show its id).
            # Presence in `sets` IS the `setCreated` record (§6.1), so an entry with
            # no live member is a recorded-but-drained set, not a missing one.
            drained = [s for s in sets.values()
                       if s.source == source_id and s.word == word
                       and not s.live]
            if drained:
                return _with_echo(
                    _retire(sdk, proj, drained[0], retire, sets), _echo)
            return {"ok": False, "receipt": _unknown_set(
                f"({source_id}, {word})", word)}
        return _with_echo(_retire(sdk, proj, live_sets[0], retire, sets), _echo)

    # ── resolution, which runs BEFORE either half of a write ──────────────
    unresolved: list[str] = []
    resolved: list[str] = []
    for token in members or ():
        member_id, ambiguous = _resolve_reference(proj, token)
        if member_id is None or ambiguous:
            unresolved.append(token)
            continue
        if member_id == source_id:
            return {"ok": False, "receipt": _refusal(
                REFUSAL_SOURCE_AS_MEMBER,
                f"{source_id} is the set's source, and a source cannot be its "
                f"own member (a self-pair)",
                "drop it from the list")}
        resolved.append(member_id)
    requested = resolved
    resolved = list(dict.fromkeys(resolved))
    if not resolved:
        # A write that resolves NO members writes NOTHING: no setCreated row, no
        # edge, no operator — so a retry cannot litter the journal with drained
        # sets.
        return {"ok": False, "receipt": _member_lines(unresolved)}

    member_kinds = read_nodes(proj, resolved)
    refusal = _member_kind_refusal(bucket, word, source_node, member_kinds)
    if refusal:
        return {"ok": False, "receipt": refusal}

    if operation == "merge":
        return _with_echo(_merge(sdk, proj, source_id, word, charge, resolved,
                                 retire, candidates, sets, unresolved), _echo)
    binding = None
    replay = False
    if batch_key:
        batch_id, index = batch_key
        if source_node is None or any(key not in member_kinds for key in requested):
            return {"ok": False, "receipt": "source and members must resolve unambiguously"}
        nodes = [source_node, *(member_kinds[key] for key in requested)]
        endpoints = [
            None if i in fresh_positions else [
                node.id, _epistemic_label(node), node.props.get("createdAt")]
            for i, node in enumerate(nodes)
        ]
        binding = _batch_bindings(rows, batch_id).get(index)
        replay = binding is not None
        if (unresolved or source_id != source or requested != members
                or (binding is not None and binding["endpoints"] != endpoints)):
            return {"ok": False, "receipt": "source and members must resolve unambiguously"}
        if binding is None:
            binding = {"batch": batch_id, "index": index, "endpoints": endpoints,
                       "carrierToken": uuid.uuid4().hex}
            if endpoints[0] is None:
                binding["carrierSource"] = source_id
            elif not any(endpoints[1:]):
                binding["carrierMember"] = requested[0]
    return _with_echo(_add(sdk, proj, source_id, word, charge, resolved,
                           candidates, sets, unresolved, promote_source=promote_source,
                           binding=binding, replay=replay), _echo)


def _unknown_set(addressed: str, word: str | None) -> str:
    """``unknown set or word`` — the state's two causes, both named (§7.6)."""
    asked = f" of the kind {word!r}" if word else ""
    return _refusal(
        REFUSAL_UNKNOWN_SET,
        f"{addressed} names no set{asked} — either no `setCreated` record "
        f"exists, or the record's word is not the selector's",
        "run `browse`, which prints each set's `setId`, and pass the one you "
        "want — or omit `set` to resolve by source")


def _ambiguous_set(candidates: list[SetState], operation: str) -> str:
    """``ambiguous set`` — naming both ids, and (on add/merge) their members.

    §7.6: on a read or ``retire`` the repair is ``set=<setId>``. On
    ``add``/``merge`` — where ``set`` is not a parameter — the refusal NAMES EACH
    CANDIDATE SET'S LIVE MEMBER IDS, because that is the only surface that can for
    a word with no read selector.
    """
    ids = ", ".join(s.set_id for s in candidates)
    if operation in ("add", "merge"):
        listed = "; ".join(
            f"{s.set_id}: {', '.join(sorted(s.live))}" for s in candidates)
        repair = (
            f"retire the duplicate's members by id — "
            f"`retire(set=<dupId>, retire=[<those ids>])` — which addresses it "
            f"by `set` and empties it. The live members are — {listed}")
    else:
        repair = ("pass `set=<setId>` — browse prints each set's id — to "
                  "address one")
    return _refusal(
        REFUSAL_AMBIGUOUS_SET,
        f"{len(candidates)} live sets share this (source, word): {ids}",
        repair)


def _member_lines(unresolved: list[str]) -> str:
    """The ``member unresolved`` lines of a partial (or empty) write."""
    return "\n".join(
        _refusal(REFUSAL_MEMBER_UNRESOLVED,
                 f"{name!r} matched 0 or 2+ entities",
                 "pass the id, or disambiguate; the other members still land "
                 "and are expanded")
        for name in unresolved)


def _member_kind_refusal(bucket: str, word: str, source_node: NodeInfo | None,
                         members: dict[str, NodeInfo]) -> str | None:
    """§3's ONE member-kind restriction: feature-vs-feature at the product.

    ``NAND`` · ``competesWith`` on a **product** source is refused when the
    members are that product's own features — the only case with a reason, since
    those pairs already carry ``hasPart``. ⛔ That is the ONLY member-kind
    restriction; a member of any other kind is permitted.

    Two arms, one rule: the member's own kind (a ``feature`` at a ``product``) and
    the journal's own knowledge (a member of a live ``hasPart`` set over this
    source), so an unkinded feature is caught by the second.
    """
    if bucket != ENTITY or word != "mutuallyExclusive":
        return None
    if not any(m.kind == "feature" for m in members.values()):
        return None
    if source_node is None or source_node.kind != "product":
        return None
    shown = ", ".join(sorted(m.id for m in members.values() if m.kind == "feature"))
    return _refusal(
        REFUSAL_WORD_NOT_PERMITTED,
        f"the members {shown} are this product's own features, and such pairs "
        f"already carry `hasPart`",
        "source the comparison at the decision event — a feature-vs-feature "
        "exclusion sources there, never at the product")


def _coopetition_notice(proj, sets: dict[str, SetState], source: str,
                        members: Iterable[str]) -> list[str]:
    """``<member> is also in <word> · N sets over it`` (§6.3, §9).

    It fires on ANY write after which the member is in ≥2 live sets over that
    source — ``add`` and ``merge`` included, not only creation — and it is
    APPENDED after the write's own standard line, never instead of it.
    """
    nodes = read_nodes(proj, members)
    out: list[str] = []
    for member in dict.fromkeys(members):
        peers = [s for s in _resolvable(
            proj, (s for s in sets.values()
                   if s.source == source and member in s.live))]
        if len(peers) < 2:
            continue
        words = list(dict.fromkeys(s.word for s in peers))
        shown = nodes[member].display if member in nodes else member
        out.append(
            f"{shown} is also in {', '.join(words)} · {len(peers)} sets over it")
    return out


def _pairs_to_add(proj, charge: str, source_id: str, members: Iterable[str],
                  nodes: dict[str, NodeInfo], own: set[str]) -> list[tuple[str, str]]:
    """Use the same projection in batch validation and the membership writer."""
    if not _priceable(nodes.get(source_id)):
        return []
    eligible = [m for m in members if _priceable(nodes.get(m))]
    desired = _pairs_for_charge(charge, source_id, eligible)
    priced = _priced_pairs_of_operator(proj, own)
    have = {frozenset(p) for pairs in priced.values() for p in pairs}
    return _missing_pairs(desired, have)


def _add(sdk, proj, source_id: str, word: str, charge: str,
         resolved: list[str], candidates: list[SetState],
         sets: dict[str, SetState], unresolved: list[str], *,
         promote_source: bool = True, binding: dict | None = None,
         replay: bool = False) -> dict:
    """``add`` — mint or reuse, then expand (§6.1, §6.3)."""
    from .projection import _cache_write_authorized

    minting = not candidates
    state = (SetState(set_id=_set_id(sdk), source=source_id, word=word,
                      charge=charge) if minting else candidates[0])

    # ── the pre-flight, over EXACTLY the pairs this write will create ──────
    members = list(dict.fromkeys([*state.live, *resolved]))
    nodes = read_nodes(proj, [*members, source_id])
    own = set(state.inventory)
    missing_pairs = _pairs_to_add(proj, charge, source_id, members, nodes, own)
    for pair in missing_pairs:
        refusal = _pair_refusal(
            sdk, proj, pair, charge, own, sets, word=word, nodes=nodes)
        if refusal is not None:
            # ⛔ On failure NOTHING is touched: no journal record, no edge, no
            # operator — and the `member unresolved` lines are SUPPRESSED,
            # because a refusal is reported ALONE (§6.3, §7.6).
            return {"ok": False, "receipt": refusal[0]}

    skipped: list[tuple[int, str]] = []
    with _cache_write_authorized(WRITE_LANE):
        couplings, created_ops = _mint_missing_pairs(
            sdk, charge, word, missing_pairs, promote_source=promote_source)
        _new_edges: list[str] = []
        _committed_members: list[str] = []
        _membership_committed = False
        try:
            # Compute snapshots read-only BEFORE any journal write so every
            # MEMBER_ADDED immediately references its minted operators (#15195).
            post_live = list(dict.fromkeys(list(state.live) + resolved))
            owned = list(dict.fromkeys(list(state.inventory) + list(created_ops)))
            snapshots = _snapshot_members(
                proj, state.source, post_live, state.charge, owned)
            _new_edges = _write_member_edges(
                sdk, proj, state, resolved, binding=binding, replay=replay)
            if minting:
                _emit_journal(sdk, SET_CREATED, state.set_id, source=source_id,
                              word=word, charge=charge)
                sets[state.set_id] = state
            added, already, _new = _write_membership(
                sdk, proj, state, resolved, initial_snapshots=snapshots,
                edges_written=True, committed_members=_committed_members)
            _membership_committed = True
            # ⛔ EVERY live member re-records, not only the ones this call named: a
            # newly added member's `member↔member` pairs are incident to members that
            # are not in `resolved`, and their snapshots must name them or a later
            # retirement leaves an operator with a deleted input (§6.4).
            if not replay or added or created_ops:
                _record_snapshots(sdk, proj, state, extra_ops=created_ops,
                                  binding=None if replay else binding)
        except BaseException:
            if not _membership_committed and _new_edges:
                committed = set(_committed_members)
                rollback = [m for m in _new_edges if m not in committed]
                if rollback:
                    _rollback_member_edges(sdk, proj, state.source, rollback)
            # Roll back only newly minted operators not already referenced by a
            # committed member snapshot, so a late failure never leaves live
            # membership with zero operators across `rebuild_all`.
            referenced = {
                oid for ids in state.live.values() for oid in (ids or ())
            }
            orphan_ops = [oid for oid in created_ops if oid not in referenced]
            if orphan_ops:
                _delete_operators(sdk, orphan_ops)
            raise

    live_now = len([m for m in state.live if m])
    lines: list[str] = []
    if minting:
        lines.append(_receipt(marker="set created",
                              create=(live_now, charge, word),
                              couplings_added=couplings, skipped=skipped))
    else:
        lines.append(_receipt(
            marker="set reused", added=added, already=already,
            couplings_added=couplings, skipped=skipped,
            now_live=live_now, now_live_changed=bool(added),
        ))
    if unresolved:
        lines.append(_member_lines(unresolved))
    lines.extend(_coopetition_notice(proj, sets, source_id, resolved))
    return {"ok": True, "receipt": "\n".join(lines),
            "set_id": state.set_id}


def _retire(sdk, proj, state: SetState, retire: list[str] | None,
            sets: dict[str, SetState]) -> dict:
    """``retire`` — end these memberships and delete THIS set's pairs (§6.2)."""
    from .projection import _cache_write_authorized

    if retire is not None and not isinstance(retire, list):
        raise SchemaUsageError("`retire` must be a list of member ids")
    wanted = _canonical_ids(proj, retire or ())
    targets = [m for m in wanted if m in state.live]
    removed = 0
    lost: set[str] = set()
    with _cache_write_authorized(WRITE_LANE):
        for member in targets:
            ops = [oid for oid in state.snapshot_for(member) if oid]
            # The mitigation read runs BEFORE the delete: after it, the operator
            # that carried the edge is gone and the count would be zero.
            lost |= _mitigations_of(proj, ops)
            _emit_journal(sdk, MEMBER_RETIRED, state.set_id, member=member)
            state.live.pop(member, None)
            state.retired.add(member)
            n, _m = _delete_operators(sdk, ops)
            removed += n
        if targets:
            _record_snapshots(sdk, proj, state)
    live_now = len([m for m in state.live if m])
    drained = live_now == 0
    if not targets:
        # §6.3's carve-out: a retire that retires NOTHING emits `retired 0`
        # alone — even though zero — and appends `now 0 live` only when the
        # addressed set ends drained.
        line = _receipt(force_retired=True, now_live=live_now,
                        now_live_changed=drained)
    else:
        line = _receipt(retired=len(targets), removed=removed,
                        mitigations=len(lost), now_live=live_now,
                        now_live_changed=True)
    return {"ok": True, "receipt": line, "set_id": state.set_id}


def _merge(sdk, proj, source_id: str, word: str, charge: str,
           resolved: list[str], retire: list[str] | None,
           candidates: list[SetState], sets: dict[str, SetState],
           unresolved: list[str]) -> dict:
    """``merge`` = ``retire`` then ``add``, in ONE receipt (§6.2).

    ⛔ The set is resolved ONCE at entry and that ``setId`` is carried through
    BOTH halves, so retiring every member inside the call does not drain it: the
    add half lands on the SAME ``setId``. (§6.4's drain rule applies to a set
    found drained AT ENTRY, never to one drained by its own call.)

    A ``merge`` finding no ``setCreated`` record — or one with no LIVE members at
    entry — IS a create: it emits the create form and carries NO operation label.
    """
    from .projection import _cache_write_authorized

    minting = not candidates
    state = (SetState(set_id=_set_id(sdk), source=source_id, word=word,
                      charge=charge) if minting else candidates[0])
    retire_ids = _canonical_ids(proj, retire or ())
    retire_targets = [m for m in retire_ids if m in state.live]
    new_members = [m for m in resolved if m not in state.live]
    readded = set(retire_targets) & set(resolved)

    # The pre-flight runs BEFORE any journal record, edge or operator, over the
    # pairs this write will CREATE — the same priceable projection expansion uses.
    nodes = read_nodes(proj, list(state.live) + new_members + [source_id])
    priceable = [
        m for m in dict.fromkeys(list(state.live) + resolved)
        if (m not in retire_targets or m in readded)
        and _priceable(nodes.get(m))
    ]
    desired = ([] if not _priceable(nodes.get(source_id)) else
               _pairs_for_charge(charge, source_id, priceable))
    priced = _priced_pairs_of_operator(proj, state.inventory)
    # Exclude operators owned by `retire_targets` from `have` so a retired-and-
    # readded member's replacement pair is validated in pre-flight AND minted
    # before the old operator is deleted or `MemberRetired` is emitted (#15195).
    retire_op_ids = {
        oid for member in retire_targets
        for oid in state.snapshot_for(member) if oid
    }
    have = {
        frozenset(p)
        for oid, pairs in priced.items()
        if oid not in retire_op_ids
        for p in pairs
    }
    own = set(state.inventory)
    missing_pairs = _missing_pairs(desired, have)
    for pair in missing_pairs:
        refusal = _pair_refusal(
            sdk, proj, pair, charge, own, sets, word=word, nodes=nodes)
        if refusal is not None:
            return {"ok": False, "receipt": refusal[0]}

    removed = 0
    lost: set[str] = set()
    skipped: list[tuple[int, str]] = []
    with _cache_write_authorized(WRITE_LANE):
        # Pre-flight and minting run before any journal mutation; read-only
        # snapshot planning also runs before any journal write. Prior operators
        # are deleted only after membership and snapshots commit, and rollback
        # deletes only unreferenced newly minted operators (#15195).
        couplings, created_ops = _mint_missing_pairs(
            sdk, charge, word, missing_pairs)
        _new_edges: list[str] = []
        _committed_members: list[str] = []
        _membership_committed = False
        try:
            retire_plan = [
                (m, [oid for oid in state.snapshot_for(m) if oid])
                for m in retire_targets
            ]
            lost = _mitigations_of(
                proj, [oid for _m, ops in retire_plan for oid in ops])
            post_live = [
                m for m in dict.fromkeys(list(state.live) + resolved)
                if m not in retire_targets or m in readded
            ]
            owned = [
                oid for oid in dict.fromkeys(list(state.inventory) + list(created_ops))
                if oid not in retire_op_ids
            ]
            snapshots = _snapshot_members(
                proj, state.source, post_live, state.charge, owned)
            _new_edges = _write_member_edges(sdk, proj, state, resolved)
            if minting:
                _emit_journal(sdk, SET_CREATED, state.set_id,
                              source=source_id, word=word, charge=charge)
                sets[state.set_id] = state
            # Commit new/re-added memberships with populated snapshots BEFORE
            # emitting MEMBER_RETIRED for non-readded targets, so a failure in
            # `_write_membership` emits no premature `MemberRetired` row.
            added, already, _new = _write_membership(
                sdk, proj, state, resolved,
                initial_snapshots=snapshots, readd=readded,
                edges_written=True, committed_members=_committed_members)
            _membership_committed = True
            for member in retire_targets:
                if member in readded:
                    continue
                _emit_journal(sdk, MEMBER_RETIRED, state.set_id,
                              member=member)
                state.live.pop(member, None)
                state.retired.add(member)
            _record_snapshots(
                sdk, proj, state,
                extra_ops=created_ops, exclude_ops=retire_op_ids)
            for _member, ops in retire_plan:
                n, _m = _delete_operators(sdk, ops)
                removed += n
        except BaseException:
            if not _membership_committed and _new_edges:
                committed = set(_committed_members)
                rollback = [m for m in _new_edges if m not in committed]
                if rollback:
                    _rollback_member_edges(sdk, proj, state.source, rollback)
            referenced = {
                oid for ids in state.live.values() for oid in (ids or ())
            }
            orphan_ops = [oid for oid in created_ops if oid not in referenced]
            if orphan_ops:
                _delete_operators(sdk, orphan_ops)
            raise

    live_now = len([m for m in state.live if m])
    lines: list[str] = []
    if minting:
        lines.append(_receipt(marker="set created",
                              create=(live_now, charge, word),
                              couplings_added=couplings, skipped=skipped))
    else:
        lines.append(_receipt(
            retired=len(retire_targets), added=added, already=already,
            removed=removed, couplings_added=couplings,
            mitigations=len(lost), skipped=skipped, now_live=live_now,
            now_live_changed=bool(added or retire_targets),
            label=_op_label(LABEL_MERGE, source_id),
        ))
    if unresolved:
        lines.append(_member_lines(unresolved))
    lines.extend(_coopetition_notice(proj, sets, source_id, resolved))
    return {"ok": True, "receipt": "\n".join(lines), "set_id": state.set_id}


# ── the reads (§7.4) ────────────────────────────────────────────────────────

def read_choices(sdk, *, read: str, source: str | None = None,
                 set_id: str | None = None,
                 decision: str | None = None) -> dict:
    """The four reads, selected by ``read`` (§7.4). The second MCP seam.

    ``read`` is an ENUMERATED selector, not a set of optional arguments: two of
    the reads are otherwise selected by the same ``source`` and would be
    indistinguishable (§7.1).

    ``browse`` takes no ``source`` and no ``set`` — it lists every set, so a set
    filter would return one line. ``participants`` has NO anchor default
    (``source`` is required unless ``set`` is given), because it is written only at
    a market and the organisation anchor could never hold one. ``decision``
    requires ``decision`` unless ``set`` is given.
    """
    if read not in ("browse", "competitors", "participants", "decision"):
        raise SchemaUsageError(
            f"`read` must be one of 'browse', 'competitors', 'participants', "
            f"'decision'; got {read!r}")
    if read == "browse":
        if source is not None:
            raise SchemaUsageError(
                "`source` is not accepted on read='browse' — it lists every "
                "set; use read='competitors' or 'participants' for one source")
        if set_id is not None:
            raise SchemaUsageError(
                "`set` is not accepted on read='browse' — it lists every set")
        return _read_browse(sdk)
    if read == "participants" and source is None and set_id is None:
        raise SchemaUsageError(
            "read='participants' requires `source` (the market) unless `set` "
            "is given — a participants set is written only at a market, so the "
            "organisation anchor could never hold one")
    if read == "decision" and decision is None and set_id is None:
        raise SchemaUsageError(
            "read='decision' requires `decision` unless `set` is given")
    proj = sdk._get_proj()
    try:
        sets = fold_journal(read_journal(proj))
    except Exception as exc:  # a read failure is a NAMED state, not a crash
        return {"ok": False, "receipt": _refusal(
            REFUSAL_GRAPH_UNREADABLE,
            f"the graph could not be read ({type(exc).__name__}: {exc})",
            "retry; persistent = outage")}
    if read == "competitors":
        return _read_competitors(proj, sets, source, set_id, "mutuallyExclusive")
    if read == "participants":
        return _read_participants(proj, sets, source, set_id)
    return _read_decision(sdk, proj, sets, decision, set_id)


def _set_by_id(sets: dict[str, SetState], set_id: str,
               word: str) -> tuple[SetState | None, str | None]:
    """Resolve a caller-supplied ``set`` — including the WORD TEST, which runs FIRST.

    §7.4: ``unknown set or word`` means the caller's ``set`` id names no set of the
    kind asked for — no ``setCreated`` record, **or** a record whose word is not
    the selector's. The word test therefore runs BEFORE any emptiness check: a
    mismatch is that state even when the set is drained or its source gone.
    """
    state = sets.get(set_id)
    if state is None:
        return None, _unknown_set(set_id, word)
    if state.word != word:
        return None, _unknown_set(set_id, word)
    return state, None


def _read_browse(sdk) -> dict:
    """One line per (resolvable) set: **source | word | charge | count | setId**."""
    from .ep_visibility import is_id_visible, resolve_visible_ids

    vis = resolve_visible_ids()
    if vis is not None and len(vis) == 0:
        return {"ok": True, "receipt": (
            'no sets recorded · start one with '
            'set(operation="add", source=<your product>, members=[…], '
            'word="mutuallyExclusive")'), "lines": []}
    proj = sdk._get_proj()
    sets = fold_journal(read_journal(proj))
    resolvable = _resolvable(proj, sets.values())
    if vis is not None:
        resolvable = [s for s in resolvable if is_id_visible(s.source, vis)]
    if not resolvable:
        return {"ok": True, "receipt": (
            'no sets recorded · start one with '
            'set(operation="add", source=<your product>, members=[…], '
            'word="mutuallyExclusive")'), "lines": []}
    resolvable.sort(key=lambda s: (s.word, s.source, s.set_id))
    nodes = read_nodes(proj, [s.source for s in resolvable])
    members_all = [
        m for s in resolvable for m in s.live
        if vis is None or is_id_visible(m, vis)
    ]
    member_nodes = read_nodes(proj, members_all)
    lines: list[str] = []
    total = 0
    for state in resolvable:
        node = nodes.get(state.source)
        current, word_ended = _currency(node)
        shown = node.display if node else state.source
        if not current and word_ended:
            shown = f"{shown} ({word_ended})"
        live = [m for m in state.live
                if (vis is None or is_id_visible(m, vis))
                and _currency(member_nodes.get(m))[0]]
        total += len(live)
        lines.append(f"{shown} | {state.word} | {state.charge.lower()} | "
                     f"{len(live)} {_plural(len(live), 'member')} | "
                     f"{state.set_id}")
    lines.append(f"{len(resolvable)} {_plural(len(resolvable), 'set')} · "
                 f"{total} {_plural(total, 'member')} across them")
    return {"ok": True, "receipt": "\n".join(lines), "lines": lines}


def _addressed_set(proj, sets: dict[str, SetState], source: str | None,
                   set_id: str | None, word: str) -> tuple[SetState | None, str | None]:
    """The one set a read addresses — by ``set`` (word-tested) or by ``(source, word)``."""
    if set_id is not None:
        return _set_by_id(sets, set_id, word)
    if not source:
        anchor, refusal = _resolve_anchor(proj)
        if refusal:
            return None, refusal
        source_id = anchor
    else:
        source_id, ambiguous = _resolve_reference(proj, source)
        if ambiguous or source_id is None:
            return None, _refusal(
                REFUSAL_SOURCE_UNRESOLVED,
                f"the supplied source {source!r} matched "
                f"{'2+ entities' if ambiguous else 'no entity'}",
                "pass an entity id, omit `source` to use the seeded "
                "organisation anchor, or address the set with `set`")
    candidates = _resolvable(proj, _existing_sets_for(sets, source_id, word))
    if len(candidates) > 1:
        return None, _ambiguous_set(candidates, "read")
    if not candidates:
        return None, None
    return candidates[0], None


def _hidden_clause(hidden: dict[str, int]) -> str | None:
    """``N ended (<word> <count>, …)`` — every rendered bucket, never silent.

    The eight forms of §7.5 (five ending statuses, the legacy ``outdated`` flag,
    ``isClosed``, a terminal stage's own id) plus the journal's ``memberRetired``
    all render through :func:`_currency` / the fold, so a bucket cannot be
    unnameable here.
    """
    if not hidden:
        return None
    total = sum(hidden.values())
    shown = ", ".join(f"{word} {count}" for word, count in sorted(hidden.items()))
    return f"{total} ended ({shown})"


def _member_buckets(
    proj,
    state: SetState,
    *,
    vis: frozenset[str] | None = None,
) -> tuple[list[str], dict[str, int]]:
    """Split a set's live fold into ``(current members, hidden bucket counts)``.

    Reads use the SHIPPED currency predicate with ``include_draft=True``: a draft
    is RETURNED for labelling rather than hidden, and the predicate's other axes
    still exclude every terminal state. A member whose NODE is gone folds as
    ``retired`` — the journal's own word for an ended membership — and is counted
    rather than returned as a live member with no node.
    """
    from .ep_visibility import is_id_visible

    live_members = (
        [m for m in state.live if is_id_visible(m, vis)]
        if vis is not None else list(state.live)
    )
    nodes = read_nodes(proj, live_members)
    current: list[str] = []
    hidden: dict[str, int] = {}
    for member in live_members:
        node = nodes.get(member)
        is_current, word = _currency(node)
        if node is None:
            hidden["retired"] = hidden.get("retired", 0) + 1
            continue
        if is_current:
            current.append(member)
            continue
        key = word or "ended"
        hidden[key] = hidden.get(key, 0) + 1
    return current, hidden


def _read_competitors(proj, sets: dict[str, SetState], source: str | None,
                      set_id: str | None, word: str) -> dict:
    """``N competitors`` + one line per competitor with its shared-set count."""
    from .ep_visibility import is_id_visible, resolve_visible_ids

    vis = resolve_visible_ids()
    state, refusal = _addressed_set(proj, sets, source, set_id, word)
    if refusal:
        return {"ok": False, "receipt": refusal}
    if state is None:
        # A read whose SOURCE has no set is an EMPTY RECEIPT, not a refusal.
        return {"ok": True, "receipt": "0 competitors", "lines": []}
    if vis is not None and not is_id_visible(state.source, vis):
        if set_id is not None:
            return {"ok": False, "receipt": _unknown_set(set_id, word)}
        return {"ok": True, "receipt": "0 competitors", "lines": []}
    current, hidden = _member_buckets(proj, state, vis=vis)
    nodes = read_nodes(proj, current)
    lines = [f"{len(current)} {_plural(len(current), 'competitor')}"]
    for member in current:
        # §3: "the number of live sets whose membership contains BOTH" — including
        # sets we do not source. A `participants` set is sourced by a market, so a
        # source-filtered count renders every such overlap as `shares 0 sets with us`
        # (§7.4's own examples are market-sourced).
        # "contains BOTH": a set's SOURCE is a participant of its own set, so
        # `s.source == state.source` satisfies the first end; a set sourced
        # elsewhere (`participants` is sourced by a MARKET) needs us in its
        # membership. Either way the member must be live in it.
        shared = [s for s in _resolvable(
            proj, (s for s in sets.values()
                   if (vis is None or is_id_visible(s.source, vis))
                   and (s.source == state.source or state.source in s.live)
                   and member in s.live))]
        shown = nodes[member].display if member in nodes else member
        if not shared:
            lines.append(f"{shown} · shares 0 sets with us")
            continue
        listed = ", ".join(f"{s.word} ({_display(s.source, nodes, proj)})"
                           for s in shared)
        lines.append(f"{shown} · shares {len(shared)} "
                     f"{_plural(len(shared), 'set')} with us: {listed}")
    clause = _hidden_clause(hidden)
    if clause:
        lines.append(clause)
    return {"ok": True, "receipt": "\n".join(lines), "lines": lines}


def _display(node_id: str, nodes: dict[str, NodeInfo], proj) -> str:
    node = nodes.get(node_id)
    if node is None:
        node = read_nodes(proj, [node_id]).get(node_id)
    return node.display if node else node_id


def _read_participants(proj, sets: dict[str, SetState], source: str | None,
                       set_id: str | None) -> dict:
    """``N candidates · not competitors`` + ``<member> · in <the set's word> (<source>)``.

    The candidate form keeps its DISCRIMINATOR so a candidate count cannot be read
    as a competitor count; the zero form is ``0 candidates · not competitors``.
    """
    from .ep_visibility import is_id_visible, resolve_visible_ids

    vis = resolve_visible_ids()
    state, refusal = _addressed_set(proj, sets, source, set_id, "hasMember")
    if refusal:
        return {"ok": False, "receipt": refusal}
    if state is None:
        return {"ok": True, "receipt": "0 candidates · not competitors",
                "lines": []}
    if vis is not None and not is_id_visible(state.source, vis):
        if set_id is not None:
            return {"ok": False, "receipt": _unknown_set(set_id, "hasMember")}
        return {"ok": True, "receipt": "0 candidates · not competitors",
                "lines": []}
    current, hidden = _member_buckets(proj, state, vis=vis)
    nodes = read_nodes(proj, current)
    source_node = read_nodes(proj, [state.source]).get(state.source)
    shown_source = source_node.display if source_node else state.source
    lines = [f"{len(current)} candidates · not competitors"]
    for member in current:
        shown = nodes[member].display if member in nodes else member
        # ⛔ the word is the SET's, not the selector's: after the 2026-12-08 collapse
        # a market's members are `hasMember`, and the line says what was stored.
        lines.append(f"{shown} · in {state.word if state else 'hasMember'} "
                     f"({shown_source})")
    clause = _hidden_clause(hidden)
    if clause:
        lines.append(clause)
    return {"ok": True, "receipt": "\n".join(lines), "lines": lines}


def _read_decision(sdk, proj, sets: dict[str, SetState], decision: str | None,
                   set_id: str | None) -> dict:
    """``alternatives: N (mutuallyexclusive) · selected: M — a, b`` + one per line.

    ⛔ This read answers from the DECISION MODEL, not from a set: the menu is the
    ``consideredIn`` edges and the selection is the ``selectedIn`` edges (#15195),
    so several chosen options — and none — are both ordinary. An exclusion set
    over the decision, when one exists, supplies the COUNT of alternatives; the
    selection always comes from the edges, because that is the one model of it.
    """
    from .ep_visibility import is_id_visible, resolve_visible_ids

    vis = resolve_visible_ids()
    if set_id is not None:
        state, refusal = _set_by_id(sets, set_id, "mutuallyExclusive")
        if refusal:
            return {"ok": False, "receipt": refusal}
        decision_id = state.source
        if vis is not None and not is_id_visible(decision_id, vis):
            return {"ok": False, "receipt": _unknown_set(set_id, "mutuallyExclusive")}
    else:
        decision_id, ambiguous = _resolve_reference(proj, decision or "")
        if ambiguous or decision_id is None or (
            vis is not None and not is_id_visible(decision_id, vis)
        ):
            return {"ok": False, "receipt": _refusal(
                REFUSAL_SOURCE_UNRESOLVED,
                f"the decision {decision!r} matched "
                f"{'2+ entities' if ambiguous else 'no entity'}",
                "pass an entity id, or address the alternatives set with `set`")}

    from .decide_wiring import participation_roles

    derived = participation_roles(sdk, decision_id)
    selected_members: list[str] = [
        m for m in derived["selected"]
        if vis is None or is_id_visible(m, vis)
    ]
    alternatives = [s for s in _resolvable(proj, _existing_sets_for(
        sets, decision_id, "mutuallyExclusive"))]
    if len(alternatives) > 1:
        return {"ok": False, "receipt": _ambiguous_set(alternatives, "read")}
    option_state = alternatives[0] if alternatives else None

    option_members: list[str] = []
    hidden: dict[str, int] = {}
    if option_state is not None:
        option_members, hidden = _member_buckets(proj, option_state, vis=vis)
    else:
        # ⛔ NO exclusion set: the MENU is still the alternatives. Reading only a
        # set would answer `0 alternatives` for a decision that plainly weighed
        # three, which is the flattening AX rule 2 forbids. ⛔ DRAFTS ARE
        # INCLUDED — the menu routinely holds draft options (the tortoise-decide
        # workflow creates them draft), and `_priceable` is a PAIR-PRICING
        # predicate, not a listing filter (#17483).
        menu = [
            m for m in derived["roles"]
            if vis is None or is_id_visible(m, vis)
        ]
        nodes_menu = read_nodes(proj, menu)
        option_members = [m for m in menu
                          if m in nodes_menu and _currency(nodes_menu[m])[0]]

    nodes = read_nodes(proj, option_members + selected_members)
    charge = (option_state.charge if option_state
              else WORD_CHARGES["mutuallyExclusive"])
    head = f"alternatives: {len(option_members)} ({charge.lower()})"
    if selected_members:
        names = ", ".join(nodes[m].display if m in nodes else m
                          for m in selected_members)
        head += f" · selected: {len(selected_members)} — {names}"
    else:
        head += " · selected: none"
    lines = [head]
    for member in option_members:
        shown = nodes[member].display if member in nodes else member
        mark = " · selected" if member in set(selected_members) else ""
        lines.append(f"{shown}{mark}")
    clause = _hidden_clause(hidden)
    if clause:
        lines.append(clause)
    return {"ok": True, "receipt": "\n".join(lines), "lines": lines}


# ── the delete cascade (§6.1) ───────────────────────────────────────────────

def delete_cascade(sdk, node_id: str) -> str | None:
    """Close every membership and delete every owned pair before a hard delete.

    A hard-deleted member folds as a RETIREMENT in EVERY set it was in (§6.1):
    ``delete_point`` on a live member is not a ``memberRetired`` record, so the
    fold would still call it live, and the ``hasMember`` edge carries no ``setId``,
    so the fold is the only way to find the member's sets. Deleting a SOURCE closes
    EVERY set it sources — ``memberRetired`` for every live member of each, and all
    of their operators — which is what makes the no-revival guarantee TRUE rather
    than merely asserted.

    Returns ONE receipt carrying the summed counts, or ``None`` when this node is
    not a set's member and not a set's source.
    """
    from .projection import _cache_write_authorized

    proj = sdk._get_proj()
    node_id = _canonical_ids(proj, [node_id])[0] if node_id else node_id
    sets = fold_journal(read_journal(proj))
    as_member = [s for s in sets.values() if node_id in s.live]
    as_source = [s for s in sets.values() if s.source == node_id]
    if not as_member and not as_source:
        return None
    removed = 0
    lost: set[str] = set()
    touched: list[SetState] = []
    with _cache_write_authorized(WRITE_LANE):
        for state in as_member:
            ops = [oid for oid in state.snapshot_for(node_id) if oid]
            lost |= _mitigations_of(proj, ops)
            _emit_journal(sdk, MEMBER_RETIRED, state.set_id, member=node_id)
            state.live.pop(node_id, None)
            state.retired.add(node_id)
            n, _m = _delete_operators(sdk, ops)
            removed += n
            touched.append(state)
        for state in as_source:
            if state in touched:
                continue
            # A SOURCE delete closes the fold of EVERY set sourced at the entity
            # — `memberRetired` for every live member of each — BEFORE the
            # `DETACH DELETE`. That is a FOLD CLOSE, not a bucket: the set is
            # gone, so its members are hidden for no member-level reason and no
            # §7.5 word applies. It is also what makes the no-revival guarantee
            # true rather than merely asserted (a re-created source id would
            # otherwise find these `memberAdded` rows still folding live).
            owned = sorted(set(state.inventory))
            lost |= _mitigations_of(proj, owned)
            for member in list(state.live):
                _emit_journal(sdk, MEMBER_RETIRED, state.set_id, member=member)
                state.live.pop(member, None)
                state.retired.add(member)
            n, _m = _delete_operators(sdk, owned)
            removed += n
            touched.append(state)
        for state in touched:
            if state.source != node_id:
                _record_snapshots(sdk, proj, state)
    nodes = read_nodes(proj, [node_id])
    node = nodes.get(node_id)
    kind = (node.labels[0].lower() if node and node.labels else "entity")
    parts: list[str] = []
    if removed:
        parts.append(f"{removed} couplings removed")
    if lost:
        parts.append(f"{len(lost)} {_plural(len(lost), 'mitigation')} lost")
    parts.append(f"deleting {kind}:{node_id}")
    return " · ".join(parts)


# ── the currency re-derivation hook (§6.1) ─────────────────────────────────

def rederive_for_currency(sdk, node_id: str,
                          verb: str) -> str | None:
    """Re-derive every set this node participates in after a currency change.

    The re-derivation hook is every transition that CHANGES a member's or a
    source's currency — promote, deprecate, invalidate, retract, archive and
    supersede — because expansion is the fold's projection and a DIFF: it adds the
    pairs that are missing and deletes only the pairs the fold no longer produces,
    so unchanged pairs and their mitigations survive any re-derivation.

    ⛔ EXPANSION DOES NOT GATE A CURRENCY WRITE. A promotion or a cascade has no
    caller and no reply to carry a third part, so a pair the pre-flight would
    refuse is SKIPPED — the currency write completes — and the skip is reported in
    that write's own receipt as a COUNT PLUS THE REASON.
    """
    from .projection import _cache_write_authorized

    proj = sdk._get_proj()
    node_id = _canonical_ids(proj, [node_id])[0] if node_id else node_id
    sets = fold_journal(read_journal(proj))
    members_of = [s for s in sets.values() if node_id in s.live]
    sources_of = [s for s in sets.values() if s.source == node_id]
    if not members_of and not sources_of:
        return None
    added = 0
    removed = 0
    lost: set[str] = set()
    skipped: list[tuple[int, str]] = []
    touched: dict[str, SetState] = {}
    for state in members_of + sources_of:
        touched.setdefault(state.set_id, state)
    with _cache_write_authorized(WRITE_LANE):
        for state in touched.values():
            current = _current_member_ids(proj, state)
            state_nodes = read_nodes(proj, [state.source, *current])
            desired = desired_pairs(state, current)
            own = set(state.inventory)
            have = owned_pair_index(proj, state)
            # delete only the pairs the fold no longer produces — the DIFF, so a
            # pair that stays keeps its operator id and its mitigations.
            stale = stale_operators(desired, have)
            if stale:
                lost |= _mitigations_of(proj, stale)
                n, _m = _delete_operators(sdk, stale)
                removed += n
            created_ops: list[str] = []
            for pair in desired:
                if frozenset(pair) in have:
                    continue
                refusal = _pair_refusal(
                    sdk, proj, pair, state.charge, own - set(stale), sets,
                    word=state.word, nodes=state_nodes)
                if refusal is not None:
                    skipped.append((1, refusal[1]))
                    continue
                op_id = _create_pair_operator(sdk, pair, state.charge,
                                              state.word)
                if op_id:
                    created_ops.append(op_id)
                    added += 1
            _record_snapshots(sdk, proj, state, extra_ops=created_ops)
    if not (added or removed or skipped):
        return None
    return _receipt(couplings_added=added, removed=removed,
                    mitigations=len(lost), skipped=skipped,
                    label=_op_label(verb, node_id))


def _current_member_ids(proj, state: SetState) -> list[str]:
    """The set's live fold members that are CURRENT — the pair projection's input.

    A non-current SOURCE projects NO pairs (§6.1): the set's operators are deleted
    and counted, while its memberships still render.
    """
    source_node = read_nodes(proj, [state.source]).get(state.source)
    if not _priceable(source_node):
        return []
    nodes = read_nodes(proj, list(state.live))
    return [m for m in state.live
            if m in nodes and _priceable(nodes[m])]


# ── the rename receipt (§7.7 W5) ───────────────────────────────────────────

RENAME_RECEIPT = "sets unchanged"


def rename_note(sdk, node_id: str) -> str | None:
    """``sets unchanged`` — an entity update that touched no set state.

    §7.7's W5: *"The name changed"* → the entity is updated, and the receipt says
    the sets did not move. It is emitted only when the node actually participates
    in a set (as a source or as a live member), so an ordinary update on an
    unrelated node gains no line at all — the receipt exists to answer *"did my
    rename disturb the landscape?"*, and answering it about a node that is in no
    set would be noise on every property write in the graph.
    """
    try:
        proj = sdk._get_proj()
        node_id = _canonical_ids(proj, [node_id])[0] if node_id else node_id
        sets = fold_journal(read_journal(proj))
    except Exception:  # a bookkeeping read must never fail an update
        return None
    if any(s.source == node_id or node_id in s.live for s in sets.values()):
        return RENAME_RECEIPT
    return None
