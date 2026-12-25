"""The ONE resolver for a tenant graph's PHYSICAL NAME — and the id-shape guard (#15138).

WHY THIS MODULE EXISTS
----------------------
A tenant graph has two facts, and `#15138` measured them being confused:

* **identity** — the graph ID (`public.graphs.id`, `api_keys.graph_id`, the
  record's `(org_id, graph_id)` tenant). Durable, opaque, `g_{hex}`, and it is
  what the record files rows under.
* **locator** — the NAMESPACE (`graphs.namespace`), i.e. the name FalkorDB is
  actually opened with. It can move (a promotion, `#10180`), so it is never
  identity.

Every surface that touches a tenant graph has to answer "which name do I open",
and before this module they answered it SIX ways: the write path read
`graphs.namespace`, the ACL *derived* `org_{org_id}_{graph_id}`, the backup
sweep read `organizations.graph_name` for the default and the row's namespace for
customs, the storage meter followed the sweep, the MCP resolver read the row, and
the discovery surface listed namespaces as "graph names". They agree only while
every row is the shape this repo mints — and disagree on a stored pre-`#3543`
`team_{org_id}_{gid}` row, which `supabase_control.moved_default_namespace`
states *"is still stored for older graphs"*.

So: **one derivation, one guard, one vocabulary.** This module is the derivation
and the guard. It owns no I/O — it takes the declared namespace as an argument,
because reading it is each caller's existing job and a second reader here would
re-create the drift it exists to remove.

⛔ **IT INVENTS NO NAMING SCHEME.** The legal shapes are the three that exist:

| shape | what it names |
|---|---|
| `org_{org_id}` | the org default's locator (the pre-promotion spelling) |
| `org_{org_id}_{gid}` | a custom graph's locator (and a PROMOTED default's) |
| `team_{org_id}` / `team_{org_id}_{gid}` | the pre-`#3543` spellings of the two above, still live on disk |

and ONE shape that is never a name: `g_{hex}`, which is an ID. A graph found on
the store under an id-shaped name is residue from an id passed where a name was
expected (`tools/reap_empty_test_graphs.py` documents exactly that bucket), and
`#15138`'s "third naming scheme" was that residue being read as a scheme. The
guard below makes it unopenable so it cannot be created again.

⛔ **VOCABULARY IS LOAD-BEARING, so read the failure before "fixing" it:** an
`org_{org_id}_backup` name is NOT a per-graph namespace (its tail is not
`g_…`), and it is NOT id-shaped. It is a plane-derived name no resolver here
mints; `accepts_as_namespace` refuses it as a namespace *this tenant's graph may
be opened under*, but `is_graph_id_shaped` is false — two different refusals, and
collapsing them would let this module start policing every self-host graph name.
"""
from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger(__name__)
_logger = logger

#: A control-plane GRAPH ID: `g_` + lowercase hex, the shape every mint produces
#: (`g_{uuid4().hex[:16]}` in `sdk._graph_create` / `ensure_default_graph_row`,
#: `g_{_short_id()}` — 26 hex — in `hosted_api._provision_graph`). Matched
#: case-insensitively and length-bounded so it covers both mint shapes without
#: swallowing a legitimate `g_` prefixed human name (`org_x_g_backup` is not a
#: bare id and never matches: the pattern is ANCHORED to the whole string).
GRAPH_ID_PATTERN = re.compile(r"g_[0-9a-f]{8,32}\Z", re.IGNORECASE)

#: The pre-`#3543` tenant prefix, still live on disk. Accepted, never minted.
LEGACY_ORG_PREFIX = "team_"
ORG_PREFIX = "org_"


class GraphIdentityError(ValueError):
    """A name is not a legal tenant-graph LOCATOR. Never raised for a read fault."""


def is_graph_id_shaped(name: Any) -> bool:
    """Is *name* a graph ID being used as a graph NAME? (Anchored, whole-string.)

    The one definition: `tools/graph_topology_census.py` classifies by it and the
    open seams refuse by it, so a row can never be a blind spot for one and
    illegal for the other.
    """
    return isinstance(name, str) and bool(GRAPH_ID_PATTERN.match(name))


def assert_openable_graph_name(name: Any, *, where: str = "graph name") -> str:
    """Return *name* if it may be opened/measured/dumped, else raise.

    Refuses exactly the phantom scheme — an id-shaped name — and nothing else.
    Deliberately narrow: a self-host deployment names its graphs freely
    (`tortoise`, `registry_tortoise`, `test_foo_tortoise`), and a guard that
    policed those would refuse graphs the product itself creates. What must never
    reach a projection is a value whose provenance is *identity*, and that is a
    shape test, not a policy.
    """
    if not isinstance(name, str) or not name:
        raise GraphIdentityError(
            f"{where}: an empty or non-string graph name cannot be opened "
            f"(got {name!r})")
    if is_graph_id_shaped(name.strip()):
        raise GraphIdentityError(
            f"{where}: {name!r} is a graph ID, not a graph name. An ID is the "
            "durable identity (public.graphs.id / api_keys.graph_id / the record "
            "tenant); the name to open is its NAMESPACE (graphs.namespace, "
            "e.g. org_<org_id>_<graph_id>). Opening an id is how a graph gets "
            "created under a name no resolver can address (#15138).")
    return name


def refuse_id_shaped_graph_name(name: Any, *, where: str = "graph name") -> Any:
    """Refuse a bare (or whitespace-padded) graph ID used as a graph name (#17344).

    Unlike :func:`assert_openable_graph_name`, permits empty strings so
    low-level projection/endpoint seams preserve #11113's ``graph_name=""``
    contract while refusing ``g_<hex>`` and ``"  g_<hex>  "``.
    """
    if isinstance(name, str) and is_graph_id_shaped(name.strip()):
        assert_openable_graph_name(name, where=where)
    return name


def org_namespace(org_id: str) -> str:
    """`org_{org_id}` — the default graph's historical locator.

    Delegates to `tortoise.sdk.canonical_org_graph_name`, which STRIPS a leading
    `org_`/`team_` before composing (`#13205`: composing twice once minted
    `team_team_{id}`, a graph no resolver could name). Imported lazily because
    `sdk` is a 64k-line module that must remain importable without this one.
    """
    from tortoise.sdk import canonical_org_graph_name

    return canonical_org_graph_name(org_id)


def per_graph_namespace(org_id: str, graph_id: str) -> str:
    """`org_{org_id}_{graph_id}` — what provisioning mints and the ACL matches.

    The same string `hosted_api._provision_graph` inserts, `sdk._graph_create`
    derives, and `acl_graph_users._graph_namespace` has always computed.
    """
    assert_org_id(org_id)
    if not isinstance(graph_id, str) or not graph_id:
        raise GraphIdentityError(f"graph id is required to name a graph (got {graph_id!r})")
    return f"org_{org_id}_{graph_id}"


def assert_org_id(org_id: Any) -> str:
    """Tenant ids are interpolated into graph names, so they are shape-checked.

    Same character class `acl_graph_users` uses for its username/pattern guards:
    an id carrying a space or a quote would break the Cypher pattern the ACL
    writes, and a newline would break a line-oriented backup object key.
    """
    if not isinstance(org_id, str) or not re.fullmatch(r"[0-9A-Za-z_-]+", org_id):
        raise GraphIdentityError(
            f"refusing to build a graph name from an unsafe tenant id {org_id!r} "
            "(ids must be [0-9A-Za-z_-])")
    return org_id


def accepts_as_namespace(org_id: str, graph_id: str | None, name: Any) -> bool:
    """Is *name* a legal locator FOR THIS tenant's graph? (Shape only, no I/O.)

    Three shapes are accepted, and each is a real one this repo stores:

    * `org_{org_id}` — the default's historical spelling. Accepted for ANY graph
      id, because a promoted default's row carries a per-graph namespace while an
      unpromoted org's carries this one, and this function is shape-only: which of
      them is CURRENT is the control plane's answer, not a string's.
    * `org_{org_id}_{gid}` — a custom graph (or a promoted default). When
      *graph_id* is given, the `gid` must equal it: a row whose namespace embeds a
      DIFFERENT id is a control-plane defect, and opening it would write graph A
      while filing the record under graph B.
    * the `team_` spellings of both, unchanged, because no data migration rewrote
      the stored namespace (`#3543`) and refusing them would make a legacy org's
      own graph unopenable.

    ⛔ **`org_id` is used RAW here, unlike `org_namespace`, which STRIPS a leading
    `org_`/`team_` (`sdk.canonical_org_graph_name`, `#13205`).** That asymmetry is
    recorded rather than resolved, and it is filed as #15224: for a prefixed id this
    function refuses `org_{bare}` and `per_graph_namespace` composes
    `org_{prefixed}_{gid}`, while `org_namespace` returns `org_{bare}` — so
    `namespace_for` can warn that a name its own sibling mints "is not a legal locator
    for this tenant". Resolving it means choosing between normalising in all four
    writers (`hosted_api._provision_graph`, `sdk._graph_create`,
    `acl_graph_users._graph_namespace`, this module) and normalising in none, and that
    choice changes WHICH GRAPH THE ACL GOVERNS — so it needs the control plane, not a
    guess from the shape of the string. Every caller that passes a BARE id — which is
    what the provision paths mint — is unaffected either way.
    """
    if not isinstance(name, str) or not name:
        return False
    if is_graph_id_shaped(name):
        return False
    assert_org_id(org_id)
    for prefix in (ORG_PREFIX, LEGACY_ORG_PREFIX):
        own = f"{prefix}{org_id}"
        if name == own:
            return True
        head = f"{own}_"
        if name.startswith(head):
            tail = name[len(head):]
            if not GRAPH_ID_PATTERN.match(tail):
                return False  # `org_{id}_backup` is not this tenant's graph name
            return graph_id is None or tail == graph_id
    return False


#: The tail of a locator that EMBEDS a graph id (`org_{org}_{gid}`, `team_…`).
#: Anchored to the end, so it can only match the id a namespace is FOR.
EMBEDDED_GRAPH_ID = re.compile(r"_(g_[0-9a-f]{8,32})\Z", re.IGNORECASE)


def assert_tenant_locator(name: Any, *, org_id: str, graph_id: str | None = None,
                          where: str = "graph name") -> str:
    """`assert_openable_graph_name` PLUS: a name may not embed a DIFFERENT graph's id.

    `assert_openable_graph_name` refuses only an id-SHAPED value, because a graph
    name is free-form on a self-host deployment. That narrowness is right for a
    free name and wrong for a name that already embeds an identity: a row whose
    namespace is `org_{other_org}_{other_gid}` is not id-shaped, so the narrow
    guard passed it, and the four seams that called only that guard (the sweep's
    two arms, the REST data path, the MCP opener) opened a graph **named for a
    different graph id** while the ACL — which resolves through `namespace_for` /
    `accepts_as_namespace` — fell back to `per_graph_namespace(org, gid)`. That is
    the same "the ACL governs a graph the writer does not" divergence this module
    exists to remove, one shape over. `accepts_as_namespace` already calls a
    mismatched id "a control-plane defect, and opening it would write graph A
    while filing the record under graph B"; this seam is that same refusal
    available to callers that hold an `org_id` and a `graph_id`.

    ⛔ **Deliberately NOT `accepts_as_namespace`, and the difference is measured.**
    That predicate also requires the name to belong to THIS tenant, which the
    repo's stored data does not always satisfy: `tests/test_backup_sweep.py` pins
    a custom graph of org `team_s` under the namespace `team_s_g_a` and a default
    under `team_myapp`, and `organizations.graph_name` is a stored NAME the
    product lets be free-form (`team_beta`). A tenant-prefix test would refuse all
    three — refusing live rows to close a shape that is a naming choice. So this
    guard refuses exactly what has no benign reading: a namespace that ends in a
    graph id other than the one the row claims. The residual is stated rather than
    implied: a foreign locator with an ABSENT or MATCHING id, and a foreign bare
    default, are not refused here — they are control-plane defects, repaired in
    the row.

    Raised rather than silently replaced by the derivation: a mismatched id is a
    defect for a human, never something to open (or dump, or meter) under a name
    no resolver minted.
    """
    checked = assert_openable_graph_name(name, where=where)
    if graph_id is None:
        return checked
    embedded = EMBEDDED_GRAPH_ID.search(checked)
    if embedded is None or embedded.group(1) == graph_id:
        return checked
    raise GraphIdentityError(
        f"{where}: {checked!r} embeds graph id {embedded.group(1)!r}, but the row "
        f"is graph {graph_id!r} of org {org_id!r}. A namespace naming a DIFFERENT "
        "graph is a control-plane defect: opening, dumping or metering it works on "
        "another graph while the record files under this one. Repair the row.")


def namespace_for(org_id: str, graph_id: str | None, declared: Any = None, *,
                  where: str = "graph name") -> str:
    """THE resolver: the name to open, for `(org_id, graph_id)`.

    *declared* is the value the caller already reads (`graphs.namespace`, or
    `organizations.graph_name` for the default). It WINS when it is a legal
    locator for this tenant — that is the whole point: the writer reads the row,
    so every other reader must answer the row's value too, or the two disagree on
    exactly the rows that drifted (pre-`#3543` `team_{org}_{gid}`).

    Falls back to the derivation only when nothing was declared, or when the
    declared value is not a locator this tenant may hold — and the fallback is
    `per_graph_namespace` for a graph-bound call and `org_namespace` for the
    default, i.e. the historical answer, never a guess.

    Raises :class:`GraphIdentityError` for an id-shaped declaration instead of
    silently ignoring it: a row declaring `namespace = 'g_…'` is the defect
    `#15138` measured, and a resolver that quietly replaced it with a derived
    name would hide it while the data stayed in the unmetered graph.

    ⛔ **The tenant id is shape-checked ONCE, before EITHER arm** (#15138 review,
    P2). `per_graph_namespace` and `accepts_as_namespace` have always run
    `assert_org_id`, but the `graph_id is None` arm reached `org_namespace` — which
    delegates to `sdk.canonical_org_graph_name` and interpolates WITHOUT a check —
    so `namespace_for('bad id!!', None)` composed `org_bad id!!` while
    `namespace_for('bad id!!', 'g_…')` raised. An id carrying a space, a quote or a
    newline breaks the Cypher pattern the ACL writes and a line-oriented backup
    object key, so the two arms must not disagree about whether an id was checked.
    Fail-closed, and no legitimate id is rejected: the charset is the one
    `acl_graph_users` already enforces at its own boundary.
    """
    assert_org_id(org_id)
    if is_graph_id_shaped(declared):
        raise GraphIdentityError(
            f"{where}: the declared namespace for {org_id}/{graph_id} is the graph "
            f"ID {declared!r} — the row is defective (an id was stored where a "
            "locator belongs); repair the row rather than opening its id")
    if declared is not None and accepts_as_namespace(org_id, graph_id, declared):
        return str(declared)
    if isinstance(declared, str) and declared:
        # ⛔ NOT silent. The fallback below is the historical answer, but for a
        # declaration that IS a real name of a different shape — the registry
        # lane's `org_{name}` (#2023) is the live example — "the historical
        # answer" names a graph the sweep keys under a DIFFERENT name, i.e. it is
        # a guess, and it is the #15138 disagreement in miniature. Warn so the
        # caller that passed a legitimate-but-unaccepted value can see it instead
        # of inheriting a wrong graph (#15138 review F6).
        _logger.warning(
            "graph_identity: declared namespace %r for %s/%s is not a legal "
            "locator for this tenant — falling back to the derivation %r",
            declared, org_id, graph_id,
            per_graph_namespace(org_id, graph_id) if graph_id else org_namespace(org_id))
    if graph_id:
        return per_graph_namespace(org_id, graph_id)
    return org_namespace(org_id)
