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


def register_identity(email: str) -> str:
    """The owner identity ``/v1/register`` anchors an org's membership to.

    ⛔ MIRROR, NOT A SECOND SOURCE OF TRUTH. ``hosted_api.register_user`` and
    the Supabase ``provision_org`` RPC seed the membership on
    ``f"reg-{sha256(email.lower())[:12]}"`` — a register call creates no auth
    user, so this deterministic per-email identity is the ONLY principal the
    org can be owned by. A teardown that wants to sign in as the org's owner
    must present a session JWT whose ``sub`` is this value.

    Drift here is caught by ``test_14858_org_teardown.py``::
    ``test_register_identity_matches_the_product_anchor``, which re-derives the
    anchor from ``tortoise/hosted_api.py``'s own source.
    """
    return f"reg-{hashlib.sha256(email.lower().encode()).hexdigest()[:12]}"


def _graph_exists(db, name: str) -> bool:
    from tortoise.graph_delete_guard import graph_exists

    try:
        return graph_exists(db, name)
    except Exception:
        logger.warning("[#14858] could not read presence of graph %r", name)
        return True


def _drop_graph(db, name: str, *, attempts: int = 3) -> None:
    """Drop ONE graph through the product's guarded door, tolerating lock contention.

    ``safe_graph_delete`` returning False is AMBIGUOUS by its own contract
    ("already absent" or "a lock refusal, nothing transmitted" — the latter is
    REAL on a shared ``TORTOISE_DB_URI`` instance, where a peer lane may hold
    ``tortoise:graph-delete-lock`` for up to ``_GRAPH_DELETE_LOCK_WAIT_S``).
    Treating the first refusal as a leak would red an innocent test that merely
    used `test_user`, so the delete is RETRIED a bounded number of times before
    the caller's presence check is allowed to call it a survivor.
    """
    import time

    from tortoise.graph_delete_guard import graph_exists, safe_graph_delete

    for attempt in range(1, attempts + 1):
        try:
            if safe_graph_delete(db, name, detach=False, drop=True):
                return
        except Exception as exc:
            logger.warning("[#14858] GRAPH.DELETE of %r raised (%r) on attempt %d",
                           name, exc, attempt)
        if not graph_exists(db, name):
            return  # absent already, or the delete landed
        if attempt < attempts:
            time.sleep(0.25 * attempt)  # a peer's lock TTL / a slow delete
    logger.warning("[#14858] GRAPH.DELETE of %r refused %d times; it is still "
                   "present and will be reported as a survivor", name, attempts)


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
        names.extend(g for g in sdk._get_proj().db.list_graphs()
                     if isinstance(g, str) and g.startswith(namespace))
    if team_graph_name and team_graph_name not in names:
        names.append(team_graph_name)

    owned_prefixes = (f"org_{org_id}", f"team_{org_id}")
    try:
        rows = sdk._get_registry().query(
            "MATCH (g:Graph {org_id:$tid}) "
            "RETURN g.namespace, g.name",
            params={"tid": org_id},
        ).result_set
    except Exception as exc:
        # reported by the caller's node check as -1, never as "clean".
        logger.warning("[#14858] could not enumerate :Graph nodes for %s (%r)",
                       org_id, exc)
        rows = []
    for row in rows:
        ns_candidate = row[0] if row else None
        if not isinstance(ns_candidate, str) or not ns_candidate.strip():
            continue
        if (ns_candidate in owned_prefixes
                or ns_candidate.startswith(tuple(p + "_" for p in owned_prefixes))
                or ns_candidate == team_graph_name
                or (namespace and ns_candidate.startswith(namespace))):
            names.append(ns_candidate)
        else:
            logger.warning(
                "[#14858] :Graph %r names a namespace that is NOT this org's "
                "(%s) — leaving it alone", ns_candidate, org_id)

    # De-dupe, order-stable.
    seen: set[str] = set()
    return [n for n in names if not (n in seen or seen.add(n))]


def _purge_registry_org_nodes(sdk, org_id: str) -> None:
    """Delete the registry nodes that make an org exist.

    Mirrors ``hosted_api._purge_registry_org``'s node cascade (#13218). Absent
    is success (every statement is a no-match delete), so a re-run is safe.
    Pinned against the product's own statement list by
    ``test_14858_org_teardown.py``::
    ``test_registry_cascade_covers_the_products_own_node_set``.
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
    for name in ordered:
        _drop_graph(db, name)

    # Presence is read with a raw GRAPH.LIST (`graph_exists`), never through a
    # projection, so the check cannot re-materialise what it is checking.
    survivors = [n for n in ordered if _graph_exists(db, n)]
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
