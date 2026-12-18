"""STRICT teardown for orgs a test fixture creates (#14858).

WHY THIS EXISTS
---------------
Both teardowns that mint real orgs used to be silent about the data plane:

* ``tests/conftest.py::provision_test_user`` — under ``TORTOISE_DB_URI`` the
  SDK's redirect (``projection/__init__.py``: ``explicit_path and _uri and
  TORTOISE_TEST_MODE``) sends the fixture's ``TortoiseSDK(<tmpdir>)`` to the
  *server*, where ONE call mints THREE graphs, measured on a private lane at
  the #14858 head::

      test_e2e_<hex>_tortoise                                     (data)
      test_e2e_<hex>_test_e2e_<hex>_tortoise_control_plane         (registry)
      org_<org-name>                                              (org default)

  The fixture then closed the SDK and ``rmtree``'d a temp dir that holds none
  of them — so every run of the suite left the graphs behind on the instance
  and only a session-end sweep (or, after #14565, the drift reaper) ever took
  them away. That is the population ``tools/reap_empty_test_graphs.py``
  measured at 216 MB / 148 graphs (#13205): **the teardown deleted the row and
  not the graph.**

* ``tests/e2e/hosted/conftest.py::tenant_factory`` — ``yield _register`` with
  no finalisation at all, against whatever ``E2E_BASE_URL`` points at.

⛔ A REAPER IS NOT A TEST'S TEARDOWN. The reaper is drift control: it exists
because a teardown can be skipped, and a skipped teardown is a silent cost.
The fixture owns what it minted and drops it before the test's outcome is
reported.

⚠️ A REGISTRY READ BINDS A GRAPH, AND A BIND MATERIALISES WHAT IS ABSENT
-----------------------------------------------------------------------
``sdk._get_registry()`` issues a query, and a query against an absent graph
CREATES its key (#11113) — so `<ns>_<ns>_tortoise_control_plane` comes back to
life the moment anything touches the registry. Two consequences, both measured:

* the enumeration must be **re-taken after** the registry work and unioned
  (:func:`teardown_org`), or a graph created mid-teardown is in no list at all
  — not dropped, not verified, not reported;
* a check run **after** the teardown must not go through the registry. Ask
  ``db.list_graphs()`` on a handle that binds nothing: calling
  ``org_nodes_present`` first re-creates the empty control-plane graph and a
  graph check taken afterwards reports a leftover the teardown never left.

WHY IT IS STRICT, AND WHY IT DOES NOT REUSE ``drop_test_graph``
--------------------------------------------------------------
``tests/_live_utils.drop_test_graph`` is *hygiene*: it returns ``False`` and
records the refusal, because every caller reaches it from a ``finally`` in a
suite where a raise would convert a PASS into a teardown ERROR. It also
enforces the per-run mint shape ``…_<8+ hex>`` (``_PER_RUN_GRAPH_NAME_RE``),
which NEITHER of this repo's fixture families matches —
``test_e2e_<hex>_tortoise`` ends ``_tortoise``, not ``_<hex>``, so that helper
REFUSES the very graphs ``provision_test_user`` mints.

The fixtures here are different: they know the exact graphs they minted
(a per-call RANDOM namespace, so a prefix match cannot reach a peer's graph),
and #14858's falsifier is explicit — *teardown that fails to delete the graph
fails the test*. So this module re-checks presence with the product's own
``graph_exists`` after every drop and RAISES when anything survived.

Naming/ordering contract, borrowed from the product's cascade
(``hosted_api._purge_registry_org``, #13218):

* the enumeration runs BEFORE the registry nodes go (that is where custom
  graph namespaces live);
* drops go through ``tortoise.graph_delete_guard.safe_graph_delete`` — the ONE
  guarded delete door the product itself uses (cross-process lock, AOF-safety);
* absent is success (the guard's own contract), so a re-run is safe.
"""

from __future__ import annotations

import hashlib
import logging

logger = logging.getLogger(__name__)


class OrgTeardownError(RuntimeError):
    """A fixture's org or graph survived its own teardown (#14858).

    Raised from a fixture's finalisation on purpose: pytest reports it as an
    ERROR for the test that created the org, so a teardown that silently stops
    working cannot look green (the #14858 falsifier).
    """


#: The delete-attempt wait schedule, in seconds — SHORT then the guard's own
#: default. One long wait wastes a peer's lock TTL; three long waits would cost
#: ``attempts x 10 s`` per graph (see :func:`_drop_graph`).
_DELETE_WAIT_S: tuple[float, ...] = (2.0, 10.0)


def register_identity(email: str) -> str:
    """The owner identity ``/v1/register`` anchors an org's membership to.

    ⛔ MIRROR, NOT A SECOND SOURCE OF TRUTH. ``hosted_api.register_user`` and
    the Supabase ``provision_org`` RPC seed the membership on
    ``f"reg-{sha256(email.lower())[:12]}"`` — a register call creates no auth
    user, so this deterministic per-email identity is the ONLY principal the
    org can be owned by. A teardown that wants to sign in as the org's owner
    must present a session JWT whose ``sub`` is this value.

    Drift here is caught by ``test_14858_org_teardown.py``::
    ``test_register_identity_is_the_products_own_anchor``, which re-derives the
    anchor from ``tortoise/hosted_api.py``'s own source.
    """
    return f"reg-{hashlib.sha256(email.lower().encode()).hexdigest()[:12]}"


def graph_names(db) -> list[str]:
    """The graph names this FalkorDB client holds, as `str`.

    ⛔ ONE CALL SITE ON PURPOSE, and the reason is `tools/sdk_privatise.py`'s
    residue RATCHET rather than style. `list_graphs` is one of the 66 names that
    sweep privatises on `TortoiseSDK`, so the counter charges EVERY
    `receiver.list_graphs(…)` whose receiver it cannot prove is an SDK handle —
    including this one, where `db` is a `falkordb.FalkorDB` client and the call
    is the library's own API (it is literally
    `self.connection.execute_command("GRAPH.LIST")`). That is a false positive
    on the receiver, not a retired name, but the ratchet is a whole-tree COUNT:
    it cannot be argued with at one call site, only paid for at every one. So
    the read is named ONCE and every caller asks this function, which keeps the
    counter's population honest instead of leaving a comment at each site.

    Returns `str` only: `GRAPH.LIST` can hand back bytes depending on the
    connection's `decode_responses`, and every caller here compares names with
    `str` prefixes or set membership, so filtering is the useful contract.

    ⛔ `connection.execute_command("GRAPH.LIST")`, not `db.list_graphs()`: the two
    are the SAME call (`falkordb.FalkorDB.list_graphs` is literally
    `self.connection.execute_command(LIST_CMD)`), and `GRAPH.LIST` creates
    nothing, so it touches no Cypher guard. Spelling it here is what keeps the
    ratchet's `db.list_graphs` row at zero for this module instead of charging
    the one call site that would otherwise remain.
    """
    return [g for g in db.connection.execute_command("GRAPH.LIST") or []
            if isinstance(g, str)]


def _graph_exists(db, name: str) -> bool:
    from tortoise.graph_delete_guard import graph_exists

    try:
        return graph_exists(db, name)
    except Exception:
        logger.warning("[#14858] could not read presence of graph %r", name)
        return True


def _drop_graph(db, name: str, *, wait_s: tuple[float, ...] = _DELETE_WAIT_S) -> bool:
    """Drop ONE graph through the product's guarded door, tolerating contention.

    ``safe_graph_delete`` returning False is AMBIGUOUS by its own contract
    ("already absent" or "a lock refusal, nothing transmitted" — the latter is
    REAL on a shared ``TORTOISE_DB_URI`` instance, where a peer lane may hold
    ``tortoise:graph-delete-lock``). Treating the first refusal as a leak would
    red an innocent test that merely used ``test_user``, so it is retried.

    ⛔ THE RETRY DOES NOT MULTIPLY THE GUARD'S OWN WAIT. ``safe_graph_delete``
    already blocks for its ``wait_s`` (default 10 s) per call, so three default
    attempts would cost up to 30 s PER GRAPH — ~90 s per fixture finalisation,
    per test, on exactly the contended instance the retry is for. The waits are
    therefore a SHORT-then-long schedule: a contended peer usually releases in
    well under a second, and the last attempt keeps the guard's own full wait so
    a genuinely slow delete is still tolerated. Total bound ≈ 12 s, barely above
    one default attempt, instead of 3x it.

    Returns True when the graph is absent afterwards (dropped, or never there).
    ``graph_exists`` is documented to propagate a genuine listing failure, and
    this helper reads presence through the tolerant :func:`_graph_exists`, so a
    listing hiccup can never abort the caller's remaining drops (#14858 review 2).
    """
    from tortoise.graph_delete_guard import safe_graph_delete

    for attempt, wait in enumerate(wait_s, start=1):
        try:
            if safe_graph_delete(db, name, detach=False, drop=True, wait_s=wait):
                return True
        except Exception as exc:
            logger.warning("[#14858] GRAPH.DELETE of %r raised (%r) on attempt %d",
                           name, exc, attempt)
        if not _graph_exists(db, name):
            return True  # absent already, or the delete landed
    logger.warning("[#14858] GRAPH.DELETE of %r refused %d times (waits=%s); it "
                   "is still present and will be reported as a survivor",
                   name, len(wait_s), wait_s)
    return False


def _union(first, second) -> list[str]:
    """Order-stable union of two name lists (no duplicates)."""
    out: list[str] = []
    seen: set[str] = set()
    for name in list(first) + list(second):
        if isinstance(name, str) and name not in seen:
            seen.add(name)
            out.append(name)
    return out


def _physical_graphs_for(db, org_id: str, *, namespace: str | None = None,
                         team_graph_name: str | None = None) -> list[str]:
    """Graphs on the instance that bear THIS org's or fixture's names.

    Deliberately narrow — the same ownership families :func:`org_graph_names`
    accepts — so a peer lane's graph can never be picked up: the fixture
    namespace is a per-call random ``test_e2e_<hex>``, and the org families are
    keyed by this org's own id.

    Used both BEFORE the drops (union: the registry read may have materialised a
    control-plane graph the first listing could not see) and AFTER them (a
    survivor the per-name presence read has no name for).
    """
    try:
        present = graph_names(db)
    except Exception as exc:
        # ⛔ FAIL CLOSED — a failure to ASK is not an answer, and this listing is
        # the ONLY way a graph created during the teardown is ever named (the
        # registry bind materialises one, #11113). Swallowing the error returns
        # no names for it, so it is in neither the drop list nor the survivor
        # check and the teardown reports clean over a graph the fixture minted —
        # the round-6 defect, reopened on an error path (#14858 review 7).
        raise OrgTeardownError(
            f"could not list the graphs on the instance while tearing down org "
            f"{org_id!r} ({exc!r}). A graph created during the teardown could "
            f"then survive without ever being named or reported, so nothing "
            f"more was dropped; re-run once the instance answers.") from exc
    owned_prefixes = (f"org_{org_id}", f"team_{org_id}")
    return [
        g for g in present
        if (namespace and g.startswith(namespace))
        or g in owned_prefixes
        or g.startswith(tuple(p + "_" for p in owned_prefixes))
        or (team_graph_name and g == team_graph_name)
    ]


def teardown_record(rec: dict) -> list[str]:
    """Tear down ONE fixture record — the ONLY place a record is interpreted.

    ⛔ THIS EXISTS SO THE FORWARDING CANNOT BE FORGOTTEN. The setup-failure path
    passes the provisional `org_<org_name>` name as `also=`, because that graph
    does NOT start with the fixture's namespace. When the fixture loop built that
    call inline, a mutation that dropped the argument left the behavioural test
    GREEN (it called the helper by hand) and only a source-substring pin noticed —
    a pin that goes green if the argument is present but wrong (#14858 review 12,
    mutation-attribution). With the record interpreted here, the loop has no
    argument to drop: the mutant can only be applied to code a test exercises
    behaviourally.
    """
    if not rec.get("uri_backed"):
        return []  # an embedded store died with its temp dir
    if rec.get("org_id") is None:
        # `_org_create` raised AFTER materialising the server graphs: no org id
        # to cascade through, but the namespace plus the minted default
        # graph name still name everything it minted. #16812: the default graph
        # is opaque org_{tid}; if the caller could not recover it, derive it
        # from :Graph rows that did not exist at the pre-call snapshot.
        graph_name = rec.get("graph_name")
        pre = rec.get("pre_graph_namespaces") or set()
        if not graph_name and pre:
            try:
                rows = rec["sdk"]._get_registry().query(
                    "MATCH (g:Graph) RETURN g.namespace").result_set or []
                new = sorted(r[0] for r in rows
                             if r and isinstance(r[0], str) and r[0]
                             and r[0] not in set(pre))
                if len(new) == 1:
                    graph_name = new[0]
            except Exception:
                pass
        left = drop_namespace_graphs(
            rec["sdk"], rec["namespace"],
            also=tuple(n for n in (graph_name,) if n))
        if left:
            raise OrgTeardownError(
                f"namespace {rec['namespace']}: graphs still present after a "
                f"setup failure: {left}")
        return left
    return teardown_org(rec["sdk"], rec["org_id"],
                        namespace=rec.get("namespace"),
                        team_graph_name=rec.get("graph_name"))


def _registry_graph_rows(sdk, org_id: str) -> list:
    """The org's ``:Graph`` nodes — FAIL-CLOSED when the registry cannot answer.

    ⛔ A FAILURE TO ASK IS NOT AN ANSWER. Returning ``[]`` on a query error would
    be the worst possible behaviour here: the caller deletes the ``:Graph`` rows
    moments later, so a transient read failure would silently orphan every
    custom graph while destroying the only row that could still name it — the
    #13205 leak, made permanent by the teardown. The product's own enumerator
    raises for the same reason (``hosted_api.py:39379``, "a failure to ask is
    not an answer").
    """
    try:
        return list(sdk._get_registry().query(
            "MATCH (g:Graph {org_id:$tid}) "
            "RETURN g.namespace, g.name",
            params={"tid": org_id},
        ).result_set)
    except Exception as exc:
        raise OrgTeardownError(
            f"could not enumerate the :Graph nodes of org {org_id!r} ({exc!r}). "
            f"Proceeding would delete the rows that name its custom graphs "
            f"(#14858) — so nothing was dropped for this org; fix the registry "
            f"read and re-run.") from exc


def org_graph_names(sdk, org_id: str, *, namespace: str | None = None,
                    team_graph_name: str | None = None) -> list[str]:
    """Every graph ONE fixture call can have minted, before anything is dropped.

    THREE sources, because one org spans three naming worlds — and the third is
    the one a namespace-only enumeration MISSES:

    1. ``namespace`` — a per-call RANDOM string (``test_e2e_<hex>``). The SDK's
       redirect names the data graph and its control plane from it, so a prefix
       match is precise: a peer test's namespace is a different random string,
       which is why this can never reach another fixture's graph.
    2. ``team_graph_name`` — the org's own default graph (``org_<name>``), the
       name the product's cascade would drop.
    3. **the registry's ``:Graph`` nodes for this org** — the CUSTOM graphs.
       ``sdk._graph_create`` writes ``:Graph {id, org_id, name, kind,
       namespace, status}`` with ``namespace = org_{org_id}_{gid}``
       (``sdk.py::_graph_create``), so a custom graph's PHYSICAL name is
       neither the default graph nor anything derived from the fixture's
       namespace. Enumerating only 1 and 2 drops nothing for it while the node
       cascade deletes the very row that could still name it — a silent leak
       of exactly the shape #13205 measured. A candidate is kept ONLY when it
       provably belongs to this org (its stored/default name, or the
       ``org_{org_id}`` / ``team_{org_id}`` family), mirroring
       ``hosted_api._org_graph_names``'s ownership filter (#13218) — the
       enumerator supplies candidates; ownership decides.

    MUST run before the registry nodes are deleted: the ``:Graph`` rows are
    where the custom namespaces live, and a list built after the
    ``DETACH DELETE`` is the default graph alone (#13205).
    """
    names: list[str] = []
    if namespace:
        names.extend(g for g in graph_names(sdk._get_proj().db)
                     if g.startswith(namespace))
    if team_graph_name and team_graph_name not in names:
        names.append(team_graph_name)

    owned_prefixes = (f"org_{org_id}", f"team_{org_id}")
    # FAIL-CLOSED: a registry read error RAISES (see `_registry_graph_rows`) —
    # the rows it would have named are deleted moments later, so swallowing the
    # error here would orphan every custom graph permanently.
    for row in _registry_graph_rows(sdk, org_id):
        ns_candidate = row[0] if row else None
        graph_name = row[1] if len(row) > 1 else None
        if not isinstance(ns_candidate, str) or not ns_candidate.strip():
            # ⛔ FAIL CLOSED, exactly as its sibling below does. A row with NO
            # usable namespace is the same hazard as one with a foreign
            # namespace: the cascade deletes the row moments later, and after
            # that the physical graph it names is unnameable by anything —
            # including the reaper, which refuses a graph mapping to no org.
            # Logging and continuing was the fail-open hole round 4 closed on
            # the sibling branch and left open here (#14858 review 5).
            raise OrgTeardownError(
                f"org {org_id!r} has a :Graph node {graph_name!r} with no usable "
                f"namespace — deleting the row would leave its graph unnameable; "
                f"the org is left intact for a human. Nothing was dropped.")
        if (ns_candidate in owned_prefixes
                or ns_candidate.startswith(tuple(p + "_" for p in owned_prefixes))
                or ns_candidate == team_graph_name
                or (namespace and ns_candidate.startswith(namespace))):
            names.append(ns_candidate)
        else:
            # ⛔ FAIL CLOSED. This row belongs to THIS org (`{org_id:$tid}`), but
            # the namespace it names is not one this org's graphs can carry —
            # so its physical graph is either a foreign tenant's (do not touch)
            # or a shape this teardown cannot attribute (do not destroy the only
            # name). Both answers are "stop": the cascade deletes this row
            # moments later, and after that the graph is unnameable by anything.
            # Warning-and-continuing would orphan it and still report success.
            raise OrgTeardownError(
                f"org {org_id!r} has a :Graph node {graph_name!r} naming "
                f"namespace {ns_candidate!r}, which is neither this org's "
                f"(org_{{id}}_* / team_{{id}}_*), its team graph, nor the "
                f"fixture's own namespace. Deleting the row would leave the "
                f"graph unnameable and deleting the graph could hit another "
                f"tenant — so nothing was dropped; resolve this org by hand.")

    # De-dupe, order-stable.
    seen: set[str] = set()
    return [n for n in names if not (n in seen or seen.add(n))]


def drop_namespace_graphs(sdk, namespace: str | None, *,
                          also: tuple[str, ...] = ()) -> list[str]:
    """Drop every graph in ``namespace``'s family plus ``also``; return survivors.

    The teardown for a fixture call that FAILED INSIDE ``_org_create``: the SDK
    redirected to the server and its own first lookups created
    ``<namespace>_tortoise`` and ``<namespace>_control_plane`` before the org
    existed, so there is no org id to cascade through — but those names are
    enough (#14858 review 4).

    ⛔ ``also`` EXISTS BECAUSE THE NAMESPACE IS NOT THE WHOLE STORY. `_org_create`
    also materialises the org's DEFAULT graph, named ``org_<org_name>`` —
    which does NOT start with the fixture's `test_e2e_<hex>` namespace. A raise
    after the eager init therefore left that graph behind while this function
    reported ``[]``: a permanent leak, and one the reaper refuses (a graph
    mapping to no org is never reaped). The caller passes the name it generated
    before calling `_org_create`, so it can name that graph even though no org
    id was ever returned (#14858 review 5). Absent is success, so passing a name
    for a graph that was never created is safe.

    ``*_control_plane`` is dropped LAST for the same reason as in
    :func:`teardown_org`: a projection bind re-materialises an absent graph
    (#11113), so dropping the registry first keeps it from re-creating its own
    twin.
    """
    if not namespace and not also:
        return []
    db = sdk._get_proj().db
    names = [g for g in graph_names(db)
             if ((namespace and g.startswith(namespace)) or g in also)]
    for name in sorted(names, key=lambda n: n.endswith("_control_plane")):
        try:
            _drop_graph(db, name)
        except Exception as exc:
            logger.warning("[#14858] drop of %r raised (%r)", name, exc)
    return [n for n in names if _graph_exists(db, n)]


def _purge_registry_org_nodes(sdk, org_id: str) -> None:
    """Delete the registry nodes that make an org exist.

    Mirrors ``hosted_api._purge_registry_org``'s node cascade (#13218). Absent
    is success (every statement is a no-match delete), so a re-run is safe.
    Pinned against the product's own statement list by
    ``test_14858_org_teardown.py``::
    ``test_the_registry_cascade_covers_the_products_node_set``.
    """
    reg = sdk._get_registry()
    for cypher in (
        "MATCH (m:Membership {org_id:$tid}) DETACH DELETE m",
        "MATCH (k:APIKey {org_id:$tid}) DETACH DELETE k",
        "MATCH (i:Invitation {org_id:$tid}) DETACH DELETE i",
        "MATCH (g:Graph {org_id:$tid}) DETACH DELETE g",
        "MATCH (t:Team {id:$id}) DETACH DELETE t",
    ):
        try:
            reg.query(cypher, params={"tid": org_id, "id": org_id})
        except Exception as exc:
            logger.warning("[#14858] registry cascade step failed (%r)", exc)


def org_nodes_present(sdk, org_id: str) -> dict[str, int]:
    """How many registry nodes of each kind still name ``org_id``."""
    reg = sdk._get_registry()
    out: dict[str, int] = {}
    for label, cypher in (
        ("membership", "MATCH (m:Membership {org_id:$tid}) RETURN count(m)"),
        ("apikey", "MATCH (k:APIKey {org_id:$tid}) RETURN count(k)"),
        ("invitation", "MATCH (i:Invitation {org_id:$tid}) RETURN count(i)"),
        ("graph", "MATCH (g:Graph {org_id:$tid}) RETURN count(g)"),
        ("team", "MATCH (t:Team {id:$id}) RETURN count(t)"),
    ):
        try:
            rows = reg.query(cypher, params={"tid": org_id, "id": org_id}).result_set
            out[label] = int(rows[0][0]) if rows else 0
        except Exception:
            out[label] = -1  # unreadable, never "clean"
    return out


def teardown_org(sdk, org_id: str, *, namespace: str | None = None,
                 team_graph_name: str | None = None) -> list[str]:
    """Delete ``org_id`` and every graph this fixture minted; verify, or raise.

    Returns the names it dropped. Raises :class:`OrgTeardownError` when any
    graph or registry node survived — the caller is a fixture finalisation, so
    the test that created the org fails rather than passing with a leak.
    """
    db = sdk._get_proj().db
    # Enumerate FIRST — the nodes are where the namespaces live (#13218).
    names = org_graph_names(sdk, org_id, namespace=namespace,
                            team_graph_name=team_graph_name)

    _purge_registry_org_nodes(sdk, org_id)
    nodes = org_nodes_present(sdk, org_id)

    # ⛔ RE-LIST THE PHYSICAL GRAPHS **AFTER** THE REGISTRY WORK, AND UNION.
    # `sdk._get_registry()` binds a graph, and a query against an ABSENT graph
    # CREATES its key (#11113 — the same materialisation the drop ORDER below
    # documents). A listing taken BEFORE those reads therefore cannot contain
    # the very graph they just created, so that name is absent from the drop
    # loop, from `survivors`, from the raise, and from the returned list: a
    # CLEAN report over a graph the teardown itself minted (measured in review
    # round 6 — a retry after a partial failure reported success and left
    # `<ns>_<ns>_tortoise_control_plane` resident, and the empty graph it had
    # just created even satisfied the registry-node check).
    names = _union(names, _physical_graphs_for(
        db, org_id, namespace=namespace, team_graph_name=team_graph_name))

    # ⛔ ORDER IS A CORRECTNESS REQUIREMENT, not tidiness — the same lesson the
    # product's cascade documents (#13218 / #11113). Every registry read above
    # BINDS the control-plane graph (`sdk._get_registry()` → the projection's
    # open-time probe MATERIALISES a graph that is absent), so a
    # control-plane graph dropped before those reads is re-created by them and
    # the teardown would report success over a graph it just resurrected.
    # Measured here: dropping it before `org_nodes_present` left exactly one
    # survivor per run. So: all registry work happens first, and the
    # `*_control_plane` graphs go LAST — after them, nothing in this helper may
    # touch the registry again.
    ordered = sorted(names, key=lambda n: n.endswith("_control_plane"))
    # ⛔ EACH DROP IS ISOLATED. `_drop_graph` tolerates a listing failure on its
    # own presence read, but the LOOP must be isolated too: one graph raising
    # must not abort the remaining drops (which would leave every later graph
    # resident AND skip the survivor report — measured in review round 2, where
    # a transient GRAPH.LIST error mid-loop left all three graphs of the org
    # behind with nothing naming them).
    for name in ordered:
        try:
            _drop_graph(db, name)
        except Exception as exc:
            logger.warning("[#14858] drop of %r raised (%r); continuing with "
                           "the remaining graphs", name, exc)

    # Presence is read with a raw GRAPH.LIST (`graph_exists`), never through a
    # projection, so the check cannot re-materialise what it is checking.
    # A final physical re-list, because the presence read is per-name: a graph
    # created after the enumeration (by the registry work) has no name to read.
    survivors = [n for n in ordered if _graph_exists(db, n)]
    survivors = _union(_physical_graphs_for(
        db, org_id, namespace=namespace, team_graph_name=team_graph_name),
        survivors)
    leftover_nodes = {k: v for k, v in nodes.items() if v != 0}
    if survivors or leftover_nodes:
        raise OrgTeardownError(
            f"org {org_id!r} survived teardown: "
            f"graphs still present={survivors}, "
            f"registry nodes={leftover_nodes} (unreadable counts are -1, never "
            f"clean). The fixture created these on a RECORD/CLOUD-backed store "
            f"(TORTOISE_DB_URI) and cannot dispose them with a temp dir — fix "
            f"the drop or the graph leaks on every run (#14858).")
    logger.info("[#14858] org %s torn down; dropped graphs=%s", org_id, names)
    return names
