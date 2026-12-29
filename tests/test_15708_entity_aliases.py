"""#15708 — entity aliases persist, index and survive; forced merges keep wording.

The defect this file keeps closed
---------------------------------
`#14922`'s evaluation of `#14910` measured `T-alias` at **0.000** with
`alias_surface_form_coverage = 0.500`: batch normalisation folded `Acme` and
`Acme Corp` into one entity node **but did not persist `Acme Corp` in
`aliases[]`**, so the folded spelling became unaddressable to later documents and
queries. Automatic `Point` paraphrase folding has the opposite hazard — an
accumulating list of paraphrases on the claim — and a USER-forced merge has a
third: the wording the user merged away must never be lost.

So this file pins three behaviours, at the coarsest grain that still proves them:

1. a folded variant spelling is persisted, indexed and addressable, and a
   re-mention never clobbers the array;
2. the alias boundary refuses generic descriptions/roles/pronouns and
   identifier/date conflicts;
3. a user-forced merge (entity OR `Point`) preserves the merged-away text as a
   durable, searchable alias, while an automatic `Point` fold writes none.

Deliberately NOT pinned here: the exact Cypher, the journal event shape, the
number of queries. Those are design, and the code is the design.
"""
from __future__ import annotations

import json
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise import alias_policy, batch_normalise
from tortoise import extractor_v2 as v2
from tortoise.search_engine import reset_circuit_breakers, run_bm25_query

# ── helpers ───────────────────────────────────────────────────────────────


def _entity_row(sdk, node_id: str) -> tuple[list[str], str | None]:
    """``(aliases, _aliasText)`` for an entity id, whichever label holds it.

    Label-agnostic ON PURPOSE: the write path's kind guard may route an
    `object`-typed payload entity to `:Subject` (#12060), and a test that pins a
    label would be pinning that design decision rather than the alias behaviour.
    """
    for label in ("Object", "Subject"):
        rows = sdk._get_proj().g.ro_query(
            f"MATCH (n:{label} {{id:$id}}) RETURN n.aliases, n._aliasText",
            params={"id": node_id},
        ).result_set
        if rows:
            return ([a for a in (rows[0][0] or ()) if isinstance(a, str)],
                    rows[0][1])
    return [], None


def _aliases_of(sdk, node_id: str) -> list[str]:
    return _entity_row(sdk, node_id)[0]


def _alias_text_of(sdk, node_id: str) -> str | None:
    return _entity_row(sdk, node_id)[1]


def _point_alias_row(sdk, node_id: str) -> tuple[list[str], str | None]:
    """``(aliases, _aliasText)`` for a point id — ONE read for the pair.

    Two readers used to ask for these separately, i.e. two round trips for one
    node's two alias columns; the callers below keep their names because the
    distinction they make is the ARRAY versus the INDEXED MIRROR.
    """
    rows = sdk._get_proj().g.ro_query(
        "MATCH (n:Point {id:$id}) RETURN n.aliases, n._aliasText",
        params={"id": node_id},
    ).result_set
    if not rows:
        return [], None
    return [a for a in (rows[0][0] or ()) if isinstance(a, str)], rows[0][1]


def _point_aliases(sdk, node_id: str) -> list[str]:
    return _point_alias_row(sdk, node_id)[0]


def _point_alias_text(sdk, node_id: str) -> str | None:
    return _point_alias_row(sdk, node_id)[1]


def _set_raw(sdk, label: str, node_id: str, **props) -> None:
    """Write arbitrary node props for a FIXTURE, through the projection's own
    extra-props lane.

    Fixtures that need a node in a state the SDK's doors refuse to create (an
    operator, a terminal claim, a bare lifecycle carrier) used a hand-rolled
    `SET` each. That is the projection's job and it already has exactly one lane
    for undeclared props, so the fixture asks for it rather than opening a second
    writer — and a raw `.query(` per fixture would also grow the
    `sdk_privatise` untyped-receiver ratchet, which has no pin to re-cut.
    """
    sdk._get_proj()._persist_extra_props(
        f"MATCH (n:{label} {{id:$id}})", {"id": node_id}, props, frozenset())


def _node_id(created: dict) -> str:
    """The node id from either write shape (`create_entity` / `_create_point`)."""
    if not isinstance(created, dict):
        return ""
    node = created.get("node")
    if isinstance(node, dict) and node.get("id"):
        return str(node["id"])
    return str(created.get("id") or "")


def _embed_list(names: list[tuple[str, str]]) -> dict:
    """A Stage-1 input: typed entity mentions only (no claims)."""
    return {"entities": [{"name": n, "kind": k} for n, k in names]}


# ── 1. the variant spelling survives the fold and stays addressable ──────


def test_a_folded_variant_is_persisted_indexed_and_addressable(sdk_factory):
    """`Acme` + `Acme Corp` fold to ONE node that answers to BOTH spellings.

    The whole `T-alias` indicator in one pass: Stage 1 says which spelling folded
    where, the write persists it, a re-mention of the canonical spelling does not
    erase it, and the variant still resolves (and is still lexically findable).
    """
    sdk = sdk_factory()
    named = [("Acme", "core:organization"), ("Acme Corp", "core:organization")]

    batch = batch_normalise.plan_batch(_embed_list(named), None)
    # ONE cluster, one canonical spelling, and the OTHER spelling recorded as its
    # alias — whichever of the two the cluster elected (the election is Stage-1
    # design; what this test proves is that the loser is not dropped).
    assert set(batch["rename_map"]) | set(batch["entity_aliases"]) == \
        {"Acme", "Acme Corp"}, batch
    canonical = next(iter(batch["entity_aliases"]))
    variant = batch["entity_aliases"][canonical][0]
    assert {canonical, variant} == {"Acme", "Acme Corp"}, batch

    survivor = _node_id(sdk.create_entity(
        "object", canonical, objectKind="core:organization",
        aliases=batch["entity_aliases"][canonical]))
    assert survivor
    assert _aliases_of(sdk, survivor) == [variant]
    # The DERIVED flat mirror is what the lexical legs actually index.
    assert _alias_text_of(sdk, survivor) == variant

    # A RE-MENTION of the canonical spelling carries no aliases. It must leave
    # the stored array exactly as the merge left it (the pre-#15708 `ON MATCH`
    # clobber).
    sdk.create_entity("object", canonical, objectKind="core:organization")
    assert _aliases_of(sdk, survivor) == [variant]

    # …and a THIRD write that carries another variant UNIONS rather than
    # replacing.
    sdk.create_entity("object", canonical, objectKind="core:organization",
                      aliases=["Acme Inc."])
    assert set(_aliases_of(sdk, survivor)) == {variant, "Acme Inc."}

    # The variant spelling resolves to the survivor through the resolver's own
    # alias rung (mode `alias`, not `folded`).
    hit, mode = v2._find_existing_entity(
        [{"id": survivor, "name": canonical, "kind": "core:organization",
          "objectKind": "core:organization",
          "aliases": _aliases_of(sdk, survivor)}],
        variant, "core:organization")
    assert (hit or {}).get("id") == survivor, (hit, mode)

    # And the alias is INDEXED — asserted against the DECLARATIONS the two text
    # legs read, because that is where the capability lives for an entity label
    # (the BM25 leg serves only point/document/source, so asking it about a
    # `subject` would return `[]` before any read and prove nothing — an earlier
    # draft of this test did exactly that and was vacuous).
    from tortoise.projection import (
        _FULLTEXT_INDEX_LABEL_FIELDS,
        FalkorProjection,
    )

    for label in ("Object", "Subject"):
        assert "_aliasText" in dict(_FULLTEXT_INDEX_LABEL_FIELDS)[label], label
        # The REQUIRED literal is the one `_schema_is_current` derives from, so
        # naming the field only in the declared tuple would leave every existing
        # graph reading current and the migration would never run.
        assert (label, "_aliasText", "FULLTEXT") in \
            FalkorProjection._REQUIRED_FULLTEXT_INDEXES, label



def test_the_alias_boundary_refuses_descriptions_roles_and_conflicts():
    """Automatic admission is proper-name-only — the whole adversarial surface.

    `entity_verdict` lets `mention_is_alias` stand down four vetoes, so a generic
    alias is not a cosmetic defect: it widens the merge door itself.
    """
    admit = alias_policy.is_admissible_entity_alias
    for bad in ("the vendor", "our main tool", "the CEO", "they",
                "the quarterly revenue recognition policy for the region"):
        assert not admit(bad, canonical_name="Acme"), bad
    for good in ("Acme Corp", "Acme Inc.", "IBM", "SOC-2", "Project Phoenix"):
        assert admit(good, canonical_name="Acme"), good

    # Identifier / date conflicts are refused; variants of the SAME value are not.
    assert not admit("billing v3 ledger", canonical_name="billing v2 ledger")
    assert not admit("Q2 budget", canonical_name="Q1 budget")
    # A version token the canonical does NOT have is a variant of that value, not
    # a contradiction of it (the conflict rule is about DISAGREEING tokens).
    assert admit("billing v2 ledger", canonical_name="billing ledger")

    # A user-forced merge bypasses the generic filter (the user asserted it) but
    # never the mechanical bounds.
    assert alias_policy.normalize_entity_aliases(
        ["the vendor"], canonical_name="Acme", filter_generic=False) == ["the vendor"]
    assert alias_policy.normalize_entity_aliases(
        ["x" * 200], canonical_name="Acme", filter_generic=False) == []
    assert len(alias_policy.normalize_entity_aliases(
        [f"Variant {i}" for i in range(40)], canonical_name="Acme")) == \
        alias_policy.MAX_ENTITY_ALIASES

    # A bare string is never char-split into per-character "aliases".
    assert alias_policy.normalize_entity_aliases(
        "Acme Corp", canonical_name="Acme") == ["Acme Corp"]
    assert alias_policy.derive_alias_text("Acme Corp") == "Acme Corp"
    assert alias_policy.derive_alias_text([]) is None


def test_a_confirmed_merge_never_deletes_a_stored_alias(sdk_factory):
    """A merge ADDS; it must never re-judge what the survivor already answers to.

    The generic-description rule is an AUTOMATIC-CAPTURE admission rule. Stored
    state has already passed whatever gate applied when it was written, and one
    of those stored spellings can be load-bearing: `#12296`'s alias escape reads
    the survivor's `aliases[]` to stand the `group_join` veto down. Running the
    capture rule over that array during a merge deletes it silently — no warning,
    no record, and a merge that SUBTRACTED.
    """
    sdk = sdk_factory()
    survivor = _node_id(sdk.create_entity("object", "Acme Holdings",
                                          objectKind="core:project",
                                          aliases=["the team"]))
    candidate = _node_id(sdk.create_entity("object", "Acme Holdings Inc.",
                                           objectKind="core:project"))
    assert survivor and candidate
    sdk._approve_merge(candidate, "merge")
    assert "the team" in {a.casefold() for a in _aliases_of(sdk, survivor)}, (
        "a confirmed merge dropped a stored alias — the capture-time generic "
        "rule must not run over state the tree already accepted")


def test_the_record_text_leg_indexes_a_captured_alias() -> None:
    """A captured alias must be SEARCHABLE on the leg that answers.

    Since `#15597` the graph's fulltext index is retired on a record-backed
    store and `record_lexical.LABEL_SERVED` answers from `props->>'_aliasText'`.
    A record carrying `aliases` and no mirror is therefore an alias the record
    leg cannot see — the `T-alias` defect one layer down. The mirror is derived
    at the record seam, in Python, so live and replay derive it identically.
    """
    from tortoise import record_projection as rp

    plan = rp.replay_plan(
        [{"type": "ObjectRegistered", "id": "o-alias", "name": "Acme",
          "aliases": ["Acme Corp"]}],
        org_id="o", graph_id="g")
    statements = getattr(plan, "statements", plan)
    rendered = json.dumps([getattr(st, "params", ()) for st in statements],
                          default=str)
    assert "_aliasText" in rendered, (
        "the record's snapshot arm did not derive `_aliasText`, so the record "
        f"text leg indexes nothing for this alias; plan={rendered}")

    # `aliases` is undeclared-but-writable, so a BARE STRING is reachable through
    # `create_entity(..., aliases="…")`. It must still derive a mirror AND be
    # stored as an array (the shape the node holds), or the two stores disagree
    # about the property and the record leg cannot see the alias.
    bare = rp.replay_plan(
        [{"type": "ObjectRegistered", "id": "o-bare", "name": "Beta",
          "aliases": "Beta Corp"}],
        org_id="o", graph_id="g")
    bare_statements = getattr(bare, "statements", bare)
    bare_rendered = json.dumps(
        [getattr(st, "params", ()) for st in bare_statements], default=str)
    assert "_aliasText" in bare_rendered, bare_rendered
    assert "Beta Corp" in bare_rendered, bare_rendered

    # A payload that writes NO alias (blank string, empty list, a non-string)
    # must not reach the record as a value either: the graph writer states the
    # property only when the array is non-empty, so recording `aliases: ""`
    # would make the two stores disagree about the property AND its shape.
    def _prop_keys(plan, table: str = "object") -> set[str]:
        """Every key of every JSON-object parameter the ENTITY row binds.

        Two traps, both of which made an earlier revision of this assertion
        vacuous or wrong:
        * the params are JSON-ENCODED STRINGS, so matching a rendered blob for the
          substring `"aliases"` never fires (the quotes are escaped) — parse each
          string parameter and read its keys;
        * a `replay_plan` also binds the JOURNAL row, whose payload is the raw
          record and legitimately carries whatever the producer sent — so the
          scan is restricted to the statement that writes `public.<table>`.
        """
        keys: set[str] = set()
        for st in getattr(plan, "statements", plan):
            if f"INSERT INTO public.{table}" not in (getattr(st, "sql", "") or ""):
                continue
            for param in getattr(st, "params", ()):
                if isinstance(param, str) and param.startswith("{"):
                    try:
                        decoded = json.loads(param)
                    except ValueError:
                        continue
                    if isinstance(decoded, dict):
                        keys |= set(decoded)
        return keys

    for worthless in ("", "   ", [], 7, [""], None):
        plan = rp.replay_plan(
            [{"type": "ObjectRegistered", "id": "o-none", "name": "Gamma",
              "aliases": worthless}],
            org_id="o", graph_id="g")
        keys = _prop_keys(plan)
        assert "aliases" not in keys, (worthless, keys)
        assert "_aliasText" not in keys, (worthless, keys)

    # POSITIVE CONTROL for the reader above: a real array records BOTH keys, so
    # the loop is not passing because `_prop_keys` sees nothing.
    good = rp.replay_plan(
        [{"type": "ObjectRegistered", "id": "o-good", "name": "Delta",
          "aliases": ["Delta Corp"]}],
        org_id="o", graph_id="g")
    good_keys = _prop_keys(good)
    assert {"aliases", "_aliasText"} <= good_keys, good_keys

    # ⛔ AND THE RECORD MUST HOLD WHAT THE WRITER WOULD HOLD — not the raw array.
    # The graph writer unions through `normalize_entity_aliases` (cap 16, fold
    # dedupe, length/word bounds); `record_lexical` serves `props->>'_aliasText'`
    # VERBATIM, so a raw 40-item or over-long array would be indexed in full by
    # the leg that ANSWERS since `#15597` while the node holds 16 (or nothing) —
    # the record offering addresses the graph never held.
    from tortoise.alias_policy import normalize_entity_aliases

    for payload in (
        [f"Variant {i}" for i in range(40)],          # cap
        ["Acme Corp Inc", "ACME CORP INC"],            # fold dedupe
        ["x" * 200, "Acme Ltd"],                       # length bound
    ):
        plan = rp.replay_plan(
            [{"type": "ObjectRegistered", "id": "o-parity", "name": "Acme",
              "aliases": payload}],
            org_id="o", graph_id="g")
        row_keys = {}
        for st in getattr(plan, "statements", plan):
            if "INSERT INTO public.object" not in (getattr(st, "sql", "") or ""):
                continue
            for param in getattr(st, "params", ()):
                if isinstance(param, str) and param.startswith("{"):
                    try:
                        decoded = json.loads(param)
                    except ValueError:
                        continue
                    if isinstance(decoded, dict):
                        row_keys |= decoded
        expected = normalize_entity_aliases(
            payload, canonical_name="Acme", filter_generic=False)
        assert row_keys.get("aliases") == expected, (payload, row_keys)
        if expected:
            assert row_keys.get("_aliasText") == " ".join(expected), row_keys
        else:
            assert "aliases" not in row_keys, row_keys


def test_a_demoted_mention_never_becomes_a_durable_alias():
    """Wave 1A's Stage-4 demotion prunes Stage-1's alias candidates.

    The ordering is the hazard: Stage 1 runs BEFORE admission, so a blocked
    phantom's spelling can sit in `entity_aliases` and `reuse_aliases`. Writing
    it would give the phantom a durable address on a real node — strictly worse
    than the phantom, because the entity search would then offer it against
    every future mention.

    ⛔ THIS CALLS THE PRODUCTION PRUNE (`extractor_v2._prune_alias_candidates`),
    not a copy of it. An earlier revision re-implemented the rule inline and
    asserted on that, which is a test of the test: deleting or narrowing the
    production prune left it green (the false-PASS shape).
    """
    batch = {"entity_aliases": {"Acme": ["the vendor", "Acme Holdings"],
                                "The Vendor": ["Acme"]},
             "reuse_aliases": [{"id": "acme-1", "name": "Acme",
                                "aliases": ["they", "Acme Holdings"]},
                               {"id": "acme-2", "name": "Acme 2",
                                "aliases": ["they"]}]}
    v2._prune_alias_candidates(batch, {"the vendor", "they"})

    assert batch["entity_aliases"] == {"Acme": ["Acme Holdings"]}, batch
    # The demoted KEY is gone — that cluster materialises nothing.
    assert "The Vendor" not in batch["entity_aliases"], batch
    # A reuse row survives only with its admissible spellings; the row with
    # none left is dropped rather than written empty.
    assert batch["reuse_aliases"] == [
        {"id": "acme-1", "name": "Acme", "aliases": ["Acme Holdings"]},
    ], batch

    # ⛔ AND THE FOLD IS WIDE. A demoted `Acme Corp.` must not leave the alias
    # `Acme Corp` on a node — `_norm` alone folds only case+whitespace, so the
    # `normalize_entity_name` half of the union is what catches the punctuation
    # variant. Nothing else in the suite pins that half.
    punct = {"entity_aliases": {"Acme": ["Acme Corp"]}, "reuse_aliases": []}
    v2._prune_alias_candidates(punct, {"Acme Corp."})
    assert punct["entity_aliases"] == {}, punct

    # ⛔ AND A SPELLING ADMISSION **KEPT** IS NEVER PRUNED, whatever else was
    # demoted for the same NAME — `_row_key` is `(name, kind)`, so one spelling
    # under two kinds is two rows, and the demoted row must not cancel the
    # address the kept row is about to write. This is the over-prune guard, and
    # it is graded HERE because the alias maps never reach the capture receipt;
    # deleting the kept-folds subtraction empties the map below.
    kept = {"entity_aliases": {"Acme Corp": ["Acme"]}, "reuse_aliases": []}
    v2._prune_alias_candidates(kept, {"Acme"}, admitted_names=["Acme"])
    assert kept["entity_aliases"] == {"Acme Corp": ["Acme"]}, kept


# ── 2. user-forced ENTITY merge ───────────────────────────────────────────


def test_a_re_mention_never_shrinks_the_record_leg(sdk_factory, tmp_path):
    """The RECORD leg must hold the union the GRAPH leg holds — on the re-mention.

    `#15708` review (P1). The graph fold UNIONS a re-mention's aliases into the
    stored array (`projection.entities._union_entity_aliases`), but the record
    row is a KEY-LEVEL merge (`props = <table>.props || EXCLUDED.props`), so a
    journal carrying the caller's PARTIAL array replaced `aliases` and its
    `_aliasText` mirror — and since `#15597` retired the graph index on a
    record-backed store, an alias that had already been captured and indexed
    stopped being searchable on the leg that answers.

    The reachable door is `create_entity(type='subject')`: it calls
    `_create_entity` UNCONDITIONALLY, so a re-mention of an existing subject
    journals a second `SubjectAdded` for that id (the object arm is gated on
    `_obj_created` and does not). So this asserts the SECOND journal line carries
    BOTH spellings — which is the discriminator: the caller's array held one.
    """
    import json as _json

    from tortoise import record_projection as rp

    sdk = sdk_factory()
    journal = str(tmp_path / "alias-journal.jsonl")
    sdk._event_log_path = journal
    sdk._event_log = None

    first = _node_id(sdk.create_entity("subject", "Acme Corp",
                                       aliases=["Acme Inc."]))
    again = _node_id(sdk.create_entity("subject", "Acme Corp",
                                       aliases=["Acme Holdings"]))
    assert first == again, (first, again)
    assert _aliases_of(sdk, first) == ["Acme Inc.", "Acme Holdings"]

    with open(journal) as fh:
        records = [_json.loads(line) for line in fh]
    added = [r for r in records if r.get("type") == "SubjectAdded"]
    assert len(added) == 2, added
    second = added[-1]
    # The journal must carry the writer's result, not the caller's array — this
    # is the assertion that fails on the pre-fix code (it held
    # `["Acme Holdings"]`, so the record's index lost `Acme Inc.`).
    assert second["aliases"] == ["Acme Inc.", "Acme Holdings"], second

    # …and the RECORD ROW built from that line carries the mirror over both, so
    # the `record_lexical.LABEL_SERVED` text expression indexes both spellings.
    plan = rp.replay_plan([second], org_id="o", graph_id="g")
    bound: dict = {}
    for st in getattr(plan, "statements", plan):
        if "INSERT INTO public.subject" not in (getattr(st, "sql", "") or ""):
            continue
        for param in getattr(st, "params", ()):
            if isinstance(param, str) and param.startswith("{"):
                try:
                    decoded = _json.loads(param)
                except ValueError:
                    continue
                if isinstance(decoded, dict) and "aliases" in decoded:
                    bound = decoded
    assert bound.get("aliases") == ["Acme Inc.", "Acme Holdings"], bound
    assert bound.get("_aliasText") == "Acme Inc. Acme Holdings", bound


def test_a_store_bound_re_mention_lands_its_spelling_and_UNIONS(
        sdk_factory, monkeypatch, tmp_path):
    """A SECOND document that binds to an existing node still lands its spelling.

    `#15794` review P1/P2 — two defects on ONE door, kept in one test because
    fixing either alone exposes the other:

    * **P1, the skip.** `plan_batch` RENAMES the payload to the store's spelling,
      so the store node is written by `create_entity` in the ordinary case and
      its id lands in `_written_ids`; the reuse write was gated on that id, so it
      was skipped EVERY time. A re-mention stream therefore never persisted a new
      spelling (`T-alias` stayed 0 for exactly the documents where a durable
      lookup key matters most).
    * **P2, the clobber.** `_update_entity` writes `SET n += $props`, so the write
      that did fire stored ONLY this batch's array — durably dropping an alias the
      node already answered to, mirror included, and journaling the same replaced
      array so a replay reproduced the loss instead of healing it.

    The state is chosen so EITHER half alone reds: the node already holds
    `Acme Corporation`, and the re-mentioned cluster brings `Acme`. A skip loses
    `Acme`; a replacement loses `Acme Corporation`.
    """
    sdk = sdk_factory()
    journal = str(tmp_path / "reuse-alias-journal.jsonl")
    sdk._event_log_path = journal
    sdk._event_log = None

    survivor = _node_id(sdk.create_entity(
        "object", "Acme Corp", objectKind="core:organization",
        aliases=["Acme Corporation"]))
    assert survivor

    # Stage 1 over the SECOND document. The store row is what S3 would hand it;
    # the planner binds the cluster to it and renames the payload to the store's
    # spelling, which is why the alias rides `reuse_aliases` and NOT
    # `entity_aliases` — the split the old id-gated skip misread.
    batch = batch_normalise.plan_batch(
        _embed_list([("Acme Corp", "core:organization"),
                     ("Acme", "core:organization")]),
        {"entities": [{"id": survivor, "name": "Acme Corp",
                       "kind": "core:organization",
                       "aliases": ["Acme Corporation"]}]})
    assert batch["stats"]["store_reuses"] == 1, batch["stats"]
    assert batch["clusters"][0]["plan"]["decision"] == "reuse", batch["clusters"]
    assert batch["rename_map"] == {"Acme": "Acme Corp"}, batch["rename_map"]
    assert batch["entity_aliases"] == {}, batch["entity_aliases"]
    assert batch["reuse_aliases"] == [
        {"id": survivor, "name": "Acme Corp", "aliases": ["Acme"]}], batch

    # The write half through the REAL capture door: the payload is what the
    # rename left behind (one entity, the store's spelling) and the alias
    # surface is Stage 1's own output. Only the LLM pipeline is stubbed — the
    # write loop under test is production code.
    out = {
        "payload": {"entities": [{"name": "Acme Corp",
                                  "kind": "core:organization"}],
                    "points": [], "events": [], "operators": []},
        "entity_aliases": dict(batch["entity_aliases"]),
        "reuse_entity_aliases": list(batch["reuse_aliases"]),
        "errors": [], "warnings": [],
    }
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(v2, "extract_session_v2", lambda *a, **k: out)
    _extracted, meta = sdk._extract_session_v2(
        [{"role": "user", "content": "Acme re-mentioned."}],
        "sess-reuse", "2026-12-11T00:00:00+00:00")
    assert not [w for w in (meta.get("warnings") or [])
                if "alias write failed" in w], meta

    # BOTH spellings: the stored one AND the re-mentioned one.
    assert _aliases_of(sdk, survivor) == ["Acme Corporation", "Acme"]
    assert _alias_text_of(sdk, survivor) == "Acme Corporation Acme"

    # …and the JOURNAL carries the same union, so the record row (and a replay)
    # reproduce the node rather than the loss.
    with open(journal) as fh:
        records = [json.loads(line) for line in fh]
    mutations = [r for r in records if r.get("type") == "EntityMutated"]
    assert mutations, [r.get("type") for r in records]
    state = mutations[-1].get("state") or {}
    assert state.get("aliases") == ["Acme Corporation", "Acme"], mutations[-1]
    assert state.get("_aliasText") == "Acme Corporation Acme", mutations[-1]

    # Durable: replay the journal into an empty graph and read the node again.
    report = sdk._get_proj().rebuild_all(
        str(tmp_path), confirm_destructive=True)
    assert report.get("corrupt_lines") == 0, report
    assert _aliases_of(sdk, survivor) == ["Acme Corporation", "Acme"]
    assert _alias_text_of(sdk, survivor) == "Acme Corporation Acme"


def test_a_merge_at_the_alias_cap_still_lands_the_folded_name(sdk_factory):
    """At `MAX_ENTITY_ALIASES`, the contract spelling must not fall off the end.

    `#15708` review (P2-D). The union is "existing spellings first" and it is
    capped, so a survivor already holding 16 aliases gained NEITHER the
    candidate's aliases NOR the candidate's folded name — and the folded name is
    the one `apply_entity_merge`'s own docstring promises unconditionally (it is
    what makes a later write of the variant resolve instead of minting a twin).
    The fold therefore owns a reserved slot: it outranks a 16th stored variant.
    """
    from tortoise.alias_policy import MAX_ENTITY_ALIASES

    sdk = sdk_factory()
    survivor = _node_id(sdk.create_entity("object", "Acme",
                                          objectKind="core:project"))
    seeded = [f"Acme Variant {i:02d}" for i in range(MAX_ENTITY_ALIASES)]
    sdk.update_knowledge(survivor, aliases=seeded)
    assert len(_aliases_of(sdk, survivor)) == MAX_ENTITY_ALIASES, \
        _aliases_of(sdk, survivor)

    candidate = _node_id(sdk.create_entity("object", "Acme Holdings",
                                           objectKind="core:project"))
    sdk._approve_merge(candidate, "merge", target_id=survivor)

    after = _aliases_of(sdk, survivor)
    assert len(after) <= MAX_ENTITY_ALIASES, after
    assert "acme holdings" in {a.casefold() for a in after}, after
    # The mirror is derived from the array that actually landed. The fold is a
    # FOLDED key (`normalize_entity_name`), which is the spelling a later write of
    # the variant resolves against.
    assert "acme holdings" in (_alias_text_of(sdk, survivor) or "").casefold(), \
        after


def test_a_forced_entity_merge_keeps_the_merged_away_name(sdk_factory):
    """`approve_merge(target_id=…)` folds a pair the queue never offered.

    The survivor must answer to the candidate's spelling afterwards, and the
    refusals must hold: a node cannot merge into itself, across labels, or with
    a `reject`.
    """
    sdk = sdk_factory()
    # `core:project` is an OBJECT kind; `core:organization` is a SUBJECT kind and
    # is redirected on the write (which is fine — but the cross-label refusal below
    # needs one of each).
    acme = _node_id(sdk.create_entity("object", "Acme",
                                      objectKind="core:project"))
    phoenix = _node_id(sdk.create_entity("object", "Project Phoenix",
                                         objectKind="core:project"))

    out = sdk._approve_merge(phoenix, "merge", target_id=acme)
    assert out["candidate_type"] == "entity", out
    assert out["target_id"] == acme, out
    assert out["method"] == "user_forced", out
    assert "project phoenix" in {
        a.casefold() for a in _aliases_of(sdk, acme)}, _aliases_of(sdk, acme)

    with pytest.raises(ValueError):
        sdk._approve_merge(acme, "merge", target_id=acme)
    with pytest.raises(ValueError):
        sdk._approve_merge(acme, "reject", target_id=acme)
    with pytest.raises(ValueError):
        sdk._approve_merge(acme, "merge", target_id="no-such-node")

    subject = _node_id(sdk.create_entity("subject", "Acme Team",
                                         subjectKind="core:team"))
    assert subject and subject != acme

    # A TERMINAL entity survivor is refused for the same reason a terminal
    # `Point` is: the alias would land where no read surface looks.
    retired = _node_id(sdk.create_entity("object", "Acme Legacy",
                                         objectKind="core:project"))
    _set_raw(sdk, "Object", retired, status="deprecated")
    other = _node_id(sdk.create_entity("object", "Acme Legacy II",
                                       objectKind="core:project"))
    with pytest.raises(ValueError):
        sdk._approve_merge(other, "merge", target_id=retired)

    # …and a node redacted by the SUPERSESSION carrier alone (no `status`) is
    # terminal too: the legacy fold still produces that shape, and no read
    # surface serves it (`live._terminal_excluded`).
    # ⛔ ALL FOUR carrier spellings, because the record fold this mirrors reads
    # `superseded_by` AND `superseded_at` — and `#10192` records that the SNAKE
    # write reached the node verbatim before its guard existed. Pinning only the
    # camel spelling let the other half be deleted silently.
    for i, carrier in enumerate(("supersededBy", "superseded_by",
                                 "supersededAt", "superseded_at")):
        carried = _node_id(sdk.create_entity(
            "object", f"Acme Carrier {i}", objectKind="core:project"))
        _set_raw(sdk, "Object", carried, **{carrier: "Acme Next"})
        third = _node_id(sdk.create_entity(
            "object", f"Acme Third {i}", objectKind="core:project"))
        with pytest.raises(ValueError):
            sdk._approve_merge(third, "merge", target_id=carried)
    with pytest.raises(ValueError):
        sdk._approve_merge(subject, "merge", target_id=acme)


# ── 3. user-forced POINT merge, and ZERO automatic Point aliases ─────────


def test_a_forced_point_merge_keeps_the_merged_away_claim(sdk_factory):
    """The candidate's text becomes a searchable alias on the survivor.

    A `Point` merge is the one place a claim's wording is preserved as an alias —
    and it must reach the lexical legs (the flat mirror), not just the array.
    """
    sdk = sdk_factory()
    first = _node_id(sdk._create_point(
        "statement", "Database uses PostgreSQL 16"))
    second = _node_id(sdk._create_point(
        "statement", "Primary datastore runs PG16"))
    assert first and second

    out = sdk._approve_merge(second, "merge", target_id=first)
    assert out["target_id"] == first, out
    aliases = _point_aliases(sdk, first)
    assert "Primary datastore runs PG16" in aliases, aliases
    assert _point_alias_text(sdk, first), (
        "the flat mirror must be derived, or the lexical legs cannot see it")

    reset_circuit_breakers()
    try:
        hits = dict(run_bm25_query(
            sdk._get_proj().g, "datastore", entity_type="point",
            excluded_statuses=()))
    finally:
        reset_circuit_breakers()
    assert first in hits, (
        f"the merged-away wording must be lexically findable on the survivor; "
        f"hits={hits}")


def test_a_forced_point_merge_refuses_operator_and_terminal_survivors(sdk_factory):
    """A preserved alias on a node nobody can read is not preserved at all."""
    sdk = sdk_factory()
    candidate = _node_id(sdk._create_point("statement", "Candidate claim"))
    operator = _node_id(sdk._create_point("statement", "Some claim"))
    _set_raw(sdk, "Point", operator, is_operator=True)
    with pytest.raises(ValueError):
        sdk._approve_merge(candidate, "merge", target_id=operator)

    dead = _node_id(sdk._create_point("statement", "Retracted claim"))
    _set_raw(sdk, "Point", dead, status="retracted")
    with pytest.raises(ValueError):
        sdk._approve_merge(candidate, "merge", target_id=dead)

    # ⛔ THE QUEUED DOOR TOO (#15708 review): a reviewer confirming a queued
    # dedup candidate is the same act as a forced merge, so the survivor check
    # covers both. Pinned on THIS door because the fix was one word away from
    # covering only the forced one and nothing else would notice.
    queued = _node_id(sdk._create_point("statement", "Queued candidate claim"))
    _set_raw(sdk, "Point", queued, dedup_candidate=True,
             dedup_target_id=dead)
    with pytest.raises(ValueError):
        sdk._approve_merge(queued, "merge")

    # …and the check is not over-broad: a DRAFT survivor still accepts a merge
    # (a draft is not terminal — it is the ordinary birth state of an
    # un-promoted claim).
    draft = _node_id(sdk._create_point("statement", "Draft survivor"))
    _set_raw(sdk, "Point", draft, status="draft")
    out = sdk._approve_merge(candidate, "merge", target_id=draft)
    assert out["target_id"] == draft, out


def test_an_automatic_point_write_adds_zero_aliases(sdk_factory):
    """D12/O4: automatic paraphrase folding must not bloat the claim.

    Each source's verbatim quote already rides its `extractedFrom` edge, so a
    capture-shaped Point write carries no `aliases` and no `_aliasText` — and a
    replay of that record writes none either.
    """
    sdk = sdk_factory()
    pid = _node_id(sdk._create_point("statement", "A paraphrased claim"))
    assert _point_aliases(sdk, pid) == []
    assert _point_alias_text(sdk, pid) in (None, "")

    # The writer's rule, stated where it is enforced: an ABSENT alias key on a
    # Point snapshot writes no property, so the fold cannot invent one.
    from tortoise.alias_policy import derive_alias_text

    assert derive_alias_text(None) is None
    assert derive_alias_text([]) is None


def test_an_update_door_bounds_a_point_alias_as_CLAIM_TEXT(sdk_factory):
    """The alias bounds are dispatched on the TARGET'S TYPE (#15708 review, P2).

    `_update_entity` applied the ENTITY bounds (120 chars / 8 words / cap 16) to
    every label, so a `:Point`'s merged-away wording written through
    `update_knowledge(<point_id>, aliases=[…])` failed the 8-word test, was
    dropped SILENTLY, and `_aliasText` was derived from the empty result — the
    claim wording `_preserve_point_merge_alias` had preserved was wiped with no
    warning and no record. Every other `:Point` alias writer already used
    `normalize_point_merge_aliases` (500 chars, no word bound), because a Point
    alias is verbatim claim text, not a proper-name variant.
    """
    sdk = sdk_factory()
    pid = _node_id(sdk._create_point("statement", "Database uses PostgreSQL 16"))
    claim = ("A full claim sentence with more than eight words that explains "
             "the prior wording in detail.")
    assert len(claim) <= 500 and len(claim.split()) > 8

    sdk.update_knowledge(pid, aliases=[claim])

    assert _point_aliases(sdk, pid) == [claim], (
        "a merged-away claim sentence must survive the update door intact")
    assert _point_alias_text(sdk, pid) == claim, (
        "the derived mirror must index the surviving wording, not an empty array")

    # …and the dispatch is not over-broad: an ENTITY alias keeps the name bound,
    # so the same sentence is still refused where it is a description, not a name.
    oid = _node_id(sdk.create_entity(
        "object", "Acme Corp", objectKind="core:organization"))
    sdk.update_knowledge(oid, aliases=[claim])
    assert claim not in _aliases_of(sdk, oid), (
        "the 8-word proper-name bound still governs an Object")


# ── 4. the two probes that gate a destructive or a diverging write ───────


class _FakeCatalogue:
    """`CALL db.indexes()` in the per-INDEX row shape.

    The catalogue is a listing of INDEXES, and `tests/test_indexes.py::_range_indexes`
    already normalises a shape where one label answers several rows ("3.x servers
    return a flat per-field list (one row per field)"), which `_graph_fulltext_labels`
    walks row by row. ⚠️ The embedded engine AND the deployed docker engine
    (measured: graph module ver 42006) both merge a label's properties into ONE
    row, so this shape is what the probe must be DEFENSIVE against, not what a
    4.20.6 box emits today.
    """

    def __init__(self, rows: list[list]) -> None:
        self._rows = rows

    def query(self, _statement, params=None):
        return SimpleNamespace(result_set=self._rows)


def _index_row(label: str, kinds: dict[str, list[str]]) -> list:
    return [label, list(kinds), dict(kinds)]


def test_the_fulltext_probe_reads_EVERY_row_for_the_label():
    """The probe must answer from ALL of a label's rows, never from the first.

    The probe gates a drop→recreate, so a False answer on a healthy index is a
    destructive action taken from a first-match reading (`#15708` review P2): if
    a label's RANGE rows lead (four of them — `id`, `name`, `canonical_name`,
    `resolved_from`), the first row names no `_aliasText`, and the healthy index
    a peer may be reading is dropped and recreated. `_schema_is_current` and
    `_graph_fulltext_labels` already merge across rows; this probe must too.

    ⚠️ Honest scope: on the deployed docker engine (graph module 42006) the
    catalogue answers ONE merged row per label — measured across the DDL, the
    legacy procedure and repeated-creation paths — so a first-match read was
    CORRECT there and this is a **defensive pin**, not a reproduction of a live
    4.20.6 defect. It is still the pin that stops the merge from being
    "simplified" back into a first-match read.
    """
    from tortoise.projection import FalkorProjection

    class _PointProbe:
        """The Point FTS probe over a fake catalogue.

        `_point_fts_field_missing` asks its question THROUGH
        `_label_fts_index_is_current` (#15708 review P3), so the stand-in
        carries only what that path reaches: `g`, the helper it calls by name,
        and the declaration it reads.
        """

        _label_fts_index_is_current = (
            FalkorProjection._label_fts_index_is_current)
        _point_fts_field_missing = FalkorProjection._point_fts_field_missing
        _POINT_FTS_TARGET_FIELDS = FalkorProjection._POINT_FTS_TARGET_FIELDS

        def __init__(self, rows: list[list]) -> None:
            self.g = _FakeCatalogue(rows)

    rows: list[list] = []
    for label in ("Object", "Subject"):
        for field in ("id", "name", "canonical_name", "resolved_from"):
            rows.append(_index_row(label, {field: ["RANGE"]}))
        rows.append(_index_row(
            label, {"name": ["FULLTEXT"], "_aliasText": ["FULLTEXT"]}))

    probe = SimpleNamespace(g=_FakeCatalogue(rows))
    for label in ("Object", "Subject"):
        assert FalkorProjection._label_fts_index_is_current(
            probe, label, FalkorProjection._entity_fts_target_fields(label)
        ) is True, label

    # …and the merge does not make the probe permissive: a RANGE index on
    # `_aliasText` is still NOT an answer (`queryNodes` needs FULLTEXT), so a
    # graph that is genuinely narrow must still read as not-current.
    narrow: list[list] = [
        _index_row("Object", {field: ["RANGE"]})
        for field in ("id", "name", "canonical_name", "resolved_from")]
    narrow.append(_index_row(
        "Object", {"name": ["FULLTEXT"], "_aliasText": ["RANGE"]}))
    assert FalkorProjection._label_fts_index_is_current(
        SimpleNamespace(g=_FakeCatalogue(narrow)), "Object",
        FalkorProjection._entity_fts_target_fields("Object")) is False

    # …and `Point` asks the SAME question through that helper (#15708 review P3),
    # in the repair polarity the drop→recreate gate reads: a RANGE row leading the
    # FULLTEXT row must NOT read as missing, and a genuinely narrow index must.
    point: list[list] = [
        _index_row("Point", {field: ["RANGE"]})
        for field in ("id", "name", "search_keys")]
    point.append(_index_row(
        "Point", {field: ["FULLTEXT"]
                  for field in FalkorProjection._POINT_FTS_TARGET_FIELDS}))
    assert _PointProbe(point)._point_fts_field_missing() is False
    assert _PointProbe(
        [_index_row("Point", {"id": ["RANGE"]})]
    )._point_fts_field_missing() is True


def test_a_bare_string_point_alias_is_not_manufactured_on_the_record():
    """The two stores must agree that a bare-string `:Point` alias is refused.

    `entities.stated_point_aliases` requires a `list`/`tuple` and writes NOTHING
    for `aliases: "Foo"`, while `alias_policy.normalize_entity_aliases` DOES
    accept a bare string for `Object`/`Subject`. The record snapshot arm wrapped
    the string for BOTH labels, so a point ended up holding and indexing
    `aliases: ["Foo"]` on the record leg while its node held neither —
    `search_knowledge` returned a point the graph could not resolve for that
    spelling (#15708 review P3).
    """
    from tortoise import record_projection as rp

    def _point_row(record: dict) -> dict:
        """Every key the ENTITY row binds, parsed out of the JSON params."""
        plan = rp.replay_plan([record], org_id="o", graph_id="g")
        row: dict = {}
        for st in getattr(plan, "statements", plan):
            if "INSERT INTO public.point" not in (getattr(st, "sql", "") or ""):
                continue
            for param in getattr(st, "params", ()):
                if isinstance(param, str) and param.startswith("{"):
                    try:
                        decoded = json.loads(param)
                    except ValueError:
                        continue
                    if isinstance(decoded, dict):
                        row |= decoded
        return row

    def _point(record_id: str, aliases) -> dict:
        return {"type": "PointAdded",
                "point": {"id": record_id, "content": "A claim",
                          "pointKind": "statement", "aliases": aliases}}

    bare = _point_row(_point("p-bare", "Foo"))
    assert "aliases" not in bare, bare
    assert "_aliasText" not in bare, bare

    # POSITIVE CONTROL: the same record shape with a real ARRAY does land both
    # keys, so the arm above is not passing because the reader sees nothing.
    good = _point_row(_point("p-good", ["Foo"]))
    assert good.get("aliases") == ["Foo"], good
    assert good.get("_aliasText") == "Foo", good
