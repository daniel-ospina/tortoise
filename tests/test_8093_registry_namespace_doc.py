"""#8093/#3543 — the graph namespaces the code MINTS and the legacy names it still accepts.

THE BEHAVIOUR THIS PINS (`#14924`)
---------------------------------
`#3543` renamed the graph-namespace prefix from `team_` to `org_`. Two things have to
hold, and neither is a document claim:

  * **what is minted** — a custom graph's namespace is `org_{org_id}_{gid}`
    (`acl_graph_users._graph_namespace`, `sdk._graph_create`'s supabase AND
    registry branches, `hosted_api._provision_graph`) and the default graph's is
    the org namespace, `org_{org_id}` / `org_{name}`. The ACL key pattern is built
    from the exact namespace, so a branch that mints the old shape no longer names
    the graph it created.
  * **what is still ACCEPTED** — the pre-rename `team_*` name stays recognised by
    the tombstone purge, the legacy graph-name resolution, the MCP list filter and
    the hosted open/probe paths. The probe is the operator-visible one: probing
    only `org_` read every pre-rename org as "node absent" and sent the onboarding
    projection down the no-write path.

Where a function is reachable hermetically it is CALLED (`_graph_namespace`,
`_org_graph_name`); where it needs a DB (`sdk._graph_create`, `_provision_graph`,
`_open_org_graph_sdk`, `_graph_has_org_namespace`) the acceptance is read from its
own source, because the branch is what has to keep existing.

⛔ WHAT IT NO LONGER PINS. It used to grade `docs/registry-graph-schema.md`
§Graph's namespace CELL — that the cell stated each derived shape, marked every
`team_` mention LEGACY, attributed each shape to the right deriver, and banned a
deployment-lane grouping in a particular phrase; plus `docs/authorization-architecture.md`'s
coarse-isolation row and its "audit finding (fixed)" note. All of that is prose:
it red on a re-wording and could not see any defect these assertions above do not
already catch, while the same `docs/`-only diff that re-cut the cell ran it on
nothing but text. A document that drifts is fixed in the document.

Hermetic: `sdk.py` / `hosted_api.py` / `backup_sweep.py` / `mcp_server.py` read as
text plus the two pure derivations. No fixture, no DB.
"""
from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
# ── 1. the custom shape is the one the code derives ─────────────────────────

def test_the_custom_graph_namespace_is_the_org_shape_in_every_minter():
    """A custom graph's namespace is `org_{org_id}_{gid}`, at every mint site.

    (1) *What value makes this test fail?*  Any minter reverting to the pre-#3543
        `team_<org_id>_<gid>` shape, or dropping one of the two `_graph_create`
        branches, while the ACL key pattern keeps assuming `org_`.
    (2) *Does the test reach it?*  Yes — `_graph_namespace` is CALLED on a sample
        org/gid (the mirror the ACL pattern is built from), and the three minters
        that need a DB (`sdk._graph_create`'s two branches,
        `hosted_api._provision_graph`, which writes the `graphs.namespace` row the
        ACL pattern must match) are pinned by symbol from their own source.
    """
    from tortoise.acl_graph_users import _graph_namespace

    derived = _graph_namespace("team_a", "g_0123abcd")
    assert derived == "org_team_a_g_0123abcd", (
        "the ACL key pattern is the graph's exact namespace "
        f"(got {derived!r}); the doc cell is pinned to this derivation")

    # `_graph_namespace` is a MIRROR of the derivers, not the only one: the cell
    # names `_graph_create` / `_provision_graph` as the sites that mint a custom
    # graph, and neither is reachable from a hermetic test (both need a DB;
    # `_provision_graph`'s Supabase branch is the one that writes the namespace
    # the ACL pattern has to match). Pin them by symbol from their own source, or
    # a change to what those two mint re-stales the cell with this pin green.
    sdk_src = (REPO / "tortoise" / "sdk.py").read_text(encoding="utf-8")
    # Two branches, two sites: the supabase one and the registry one (the only
    # live custom-graph path when no `namespace=` is passed). A bare substring
    # test is satisfied by EITHER site, so renaming one branch alone stayed green
    # — count the template, and bind the registry branch by its neighbour gid
    # line, so neither branch can be changed on its own.
    template = 'ns = namespace or f"org_{org_id}_{gid}"'
    assert sdk_src.count(template) >= 2, (
        "`sdk._graph_create` must keep minting `org_{org_id}_{gid}` in BOTH of "
        "its branches (supabase and registry) — one renamed branch means the "
        "ACL key pattern no longer names the graph that branch created, while "
        "the cell keeps stating the shape")
    assert ('gid = f"g_{_uuid.uuid4().hex[:16]}"\n        ' + template) in sdk_src, (
        "`sdk._graph_create`'s REGISTRY branch (the random gid, unlike the "
        "supabase branch's deterministic one) must keep minting "
        "`org_{org_id}_{gid}` — it is the live custom-graph path")
    hosted_src = (REPO / "tortoise" / "hosted_api.py").read_text(encoding="utf-8")
    assert '''ns = f"org_{org['id']}_{gid}"''' in hosted_src, (
        "`hosted_api._provision_graph`'s Supabase branch must keep minting "
        "`org_{org_id}_{gid}` — it writes the `graphs.namespace` row the ACL "
        "key pattern is built from, and no other test reaches that branch")


def test_the_default_graph_namespace_is_the_org_namespace_not_legacy_team():
    """The default graph's namespace is the ORG namespace: `org_…`, never `team_<name>`.

    (1) *What value makes this test fail?*  `_org_graph_name` reverting to
        `team_<name>` (the pre-#3543 fallback) or re-deriving over a stored
        `graph_name` instead of using it verbatim.
    (2) *Does the test reach it?*  Yes — the shared export/open seam is CALLED on
        an org with no stored name and on one with a stored name.
    """
    from tortoise.hosted_api import _org_graph_name

    assert _org_graph_name({}, "team_x") == "org_team_x", (
        "the org namespace fallback is org_{org_id} (#3543 rename)")
    assert _org_graph_name({"graph_name": "org_team_y"}, "team_x") == "org_team_y", (
        "a stored graph_name wins verbatim — the default graph's namespace "
        "IS that stored name")


# ── 2. the legacy prefix is stated as legacy, and is really still recognised ─

def test_every_live_acceptance_still_recognises_the_legacy_team_prefix():
    """The pre-rename `team_*` name stays ACCEPTED, at every acceptance site.

    No migration rewrites a `team_*` namespace, so every path that resolves a graph
    by name has to keep recognising it — the purge's namespace drop AND its
    artifact-ownership guard (separate acceptances in the same purge path: one
    decides whether to drop the graph, the other whether the archive it is about
    to delete is provably this org's), the MCP list filter, and the two
    hosted-path acceptances (the existence PROBE and the legacy OPEN). The set is
    enumerated by SITE, not counted: a number here re-stales the moment a sixth
    acceptance is added, and the pin cannot see an addition — only a removal. The
    hosted pair is the one with the operator-visible consequence: probing only
    ``org_`` made every pre-rename org read "node absent" and sent the onboarding
    projection down the no-write path (#3543 on the probe), and the MCP comment
    records that the two list filters "must agree or a legacy org's graphs become
    invisible here alone".

    (1) *What value makes this test fail?*  Any listed acceptance dropping the
        pre-rename shape — the purge's `team_{org_id}_{gid}` namespace drop, the
        purge's `team_{org_id}_{graph_id}` artifact-ownership guard, the MCP
        resolution's `team_{org_id}`, the hosted probe's `team_{org_id}`
        alternative, or the hosted legacy open — i.e. a pre-rename org silently
        becoming unreachable or undeletable.
    (2) *Does the test reach it?*  Yes — each acceptance is read from the
        committed source that has to contain it. Every DECISION line is pinned
        with the literal that feeds it,
        because a literal on its own is inert: the guard can be re-prefixed, an
        `any()` inverted to `all()`, or a filter expression neutered while the
        string it reads survives elsewhere in the file. So the pins are
        - the purge's artifact guard as `ns_trusted = bool(namespace) and
          namespace in gid_namespaces` (a set can be built and never consulted),
        - the MCP filter as its `return [namespace for namespace in graphs if namespace in own]` line,
        - the hosted legacy open as the `if`/`return` pair,
        - the hosted probe as its `any(... for name in (…))` expression.
        The pin still cannot see an ADDITION of a further acceptance — only a
        removal or a weakened decision — which is why the docstring names the
        sites and does not claim a closed count.
    """
    source = (REPO / "tortoise" / "backup_sweep.py").read_text(encoding="utf-8")
    assert 'f"team_{org_id}_{gid}"' in source, (
        "the tombstone purge guard must keep accepting the pre-#3543 "
        "`team_{org_id}_{gid}` namespace (no migration rewrites it)")
    assert 'f"org_{org_id}_{gid}"' in source, (
        "and the current derivation must stay alongside it")
    # The ARTIFACT half of the same purge: `_purge_graph_storage` decides whether
    # the archive it is about to delete is provably this org's by testing the
    # namespace against both spellings. Dropping the legacy arm alone would let a
    # pre-rename graph's archive be deleted on a name that proves nothing, while
    # the cell keeps claiming the purge recognises `team_*`.
    assert 'f"team_{org_id}_{graph_id}"' in source, (
        "the purge's artifact-ownership guard must keep trusting the pre-#3543 "
        "`team_{org_id}_{graph_id}` namespace — it is the artifact half of the "
        "same back-compat the cell claims")
    assert 'f"org_{org_id}_{graph_id}"' in source, (
        "and the current namespace alongside it, or every post-#3543 graph's "
        "archive becomes ambiguous")
    assert "ns_trusted = bool(namespace) and namespace in gid_namespaces" in source, (
        "the artifact guard's DECISION must keep consulting `gid_namespaces` — "
        "the set existing proves nothing if the trust test stops reading it")

    mcp = (REPO / "tortoise" / "mcp_server.py").read_text(encoding="utf-8")
    assert 'f"team_{org_id}"' in mcp, (
        "the legacy graph-name resolution must keep accepting the pre-#3543 "
        "`team_{org_id}` org namespace")
    assert 'f"org_{org_id}"' in mcp, (
        "and the current org namespace alongside it")
    assert "return [namespace for namespace in graphs if namespace in own]" in mcp, (
        "the MCP listing must keep FILTERING by the resolved set — an "
        "unfiltered return would list every org's graphs, which is the "
        "cross-tenant exposure the surrounding comment warns about")

    hosted = (REPO / "tortoise" / "hosted_api.py").read_text(encoding="utf-8")
    assert '(f"org_{org_id}", f"team_{org_id}")' in hosted, (
        "`_graph_has_org_namespace` must keep probing BOTH prefixes: probing "
        "only `org_` reported 'node absent' for every pre-rename org, which "
        "sent the onboarding projection down the no-write FLOW-defaults path "
        "(#3543)")
    assert ("return any(name in listed\n"
            "               for name in (f\"org_{org_id}\", f\"team_{org_id}\"))") in hosted, (
        "the probe's DECISION must stay an `any` over both names — `all` would "
        "require both spellings to exist, so a healthy org would read as "
        "absent (and an org with both would read as the only present one)")
    assert 'if f"team_{org_id}" in listed:\n        return _make_sdk(graph_name=f"team_{org_id}")' in hosted, (
        "`_open_org_graph_sdk` must keep OPENING a legacy org by its pre-#3543 "
        "name: the GUARD and the argument together — a re-prefixed guard leaves "
        "the argument present but the branch dead, which reads as back-compat "
        "while opening nothing")


# ── 3. the derivations cannot drift back ─────────────────────────────────

