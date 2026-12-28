"""The `tortoise_query` destination — the invariants that OUTLIVE the archived door.

#11609 lane P12 archived `tortoise_query` (owner ruling 2026-11-12: everything outside the
approved 27 is removed, not forwarded). FOUR suites went with it —
`test_12500_query_args_dropped`, `test_12372_entity_type_dropped`,
`test_12455_text_filters_dropped`, `test_12582_kind_typeerror` — because each pinned an
ARGUMENT SURFACE of that one handler (`filters=`, `text=`, `page=`, `entity_type=` on a
structural read). ⛔ NONE of those four is "no longer expressible": the MCP handler
`tortoise_search_knowledge` DECLARES `entity_type` (and neither `filters=`, `text=` nor
`page=`), while the SDK method behind it declares `entity_type` AND `**filters` — so at
one layer or the other all four were still accepted, and `text=`/`page=` fell into
`**filters` as property filters that match nothing (`n.`text` = $text`). The premise
this paragraph first shipped with ("`search_knowledge` does not accept those
arguments") was therefore false, and the defects were expressible again — measured,
#12372's `total` 15842 served to an `entity_type="operator"` request. Rounds 2 and 4
of this batch's review caught it: all four refusals were CARRIED into `search_knowledge`
in the same change, and are pinned at the bottom of this file. Deleting a suite is only
honest with that replacement in the tree.
⛔ `test_10602_query_limit_bound` did NOT go: it held three subjects that were never about
the door (a census doc, the served skills, the retirement map), and those stayed in that
file. Its twelve door-bound cases left, and the half of the invariant that outlived the
door is pinned HERE (below) — the two files are a pair, not a handoff (#11609 lane P12
review, finding 6, corrected against the tree: this paragraph used to count five gone and
list the file that is still on it).

⛔ This file is what makes that deletion honest. It pins the invariants that were NOT
about the door's spelling, at the destination that now carries them:

  1. **#10602 — the exact read is BOUNDED.** The door's binding was corrected from
     `sdk.query` (no `LIMIT` in its Cypher: the whole 15,708-row label, -32009 at the 10 s
     transport bound) to `_paginated_query`. That hazard belongs to the ACCESSOR, not the
     door, so it is asserted on the arm the door's pointers now name.
  2. **#12582 — a non-string `kind` is REFUSED, not served as an empty page.** The guard
     moved into `tortoise_search_knowledge` in the same batch that archived the door, so the
     wrong-empty class (#6146) stays closed on the read that replaced it.
  3. **One hop.** Both retired pointers name a LIVE tool with the discriminator that selects
     the arm, and the two still-served aliases answer through it.
  4. **#12372 — a non-Point `entity_type` is REFUSED on the arms that cannot serve it.**
     `full_text` and `tag` read the Point population through accessors that take no entity
     type, so a non-Point request must be refused rather than served as Points.
  5. **#12455 — `filters=` on the `tag` arm is REFUSED.** `_query_points_by_tag` takes the
     tag alone; the `full_text` arm forwards `**filters` to `list_knowledge`, so only the
     tag arm can drop them. Both halves are pinned, so the refusal cannot widen into a read
     that works.

Each test is written to fail if the property is removed, not to restate the implementation:
`1` reads the call the arm actually makes, `2` reads the refusal AND the empty call log,
`3` reads the registry map the shim consults.
"""
from __future__ import annotations

import inspect
import re

import pytest


@pytest.fixture(autouse=True)
def _stdio_transport():
    """`_safe` fails CLOSED when no transport mode is set (#236), answering an auth
    error before any SDK call — which would make every assertion here measure the gate
    instead of the arm. `test_mcp_server.py` sets the same mode for the same reason."""
    from tortoise.mcp_auth import _transport_mode

    token = _transport_mode.set("stdio")
    try:
        yield
    finally:
        _transport_mode.reset(token)


# ── 1. the exact read is bounded (#10602) ───────────────────────────────────────────────


class TestTheExactReadIsBounded:
    """`mode="full_text"` must reach the accessor that APPLIES a limit."""

    def _sdk(self, monkeypatch):
        """A double that records which accessor the arm reaches.

        Both spellings are present on purpose: the defect #10602 fixed was reaching
        `_query` (no LIMIT) instead of `_paginated_query` (LIMIT + total order), so a
        double carrying only the right one could not distinguish the two.
        """
        from tortoise import mcp_server

        calls: list[tuple[str, dict]] = []

        class _SDK:
            def _query(self, **kw):
                calls.append(("query", kw))
                return [{"id": "unbounded"}]

            def _paginated_query(self, **kw):
                calls.append(("paginated_query", kw))
                return {"results": [], "total": 0, "hasMore": False}

            def list_knowledge(self, kind="claim", *, point_kind=None, limit=20,
                               offset=0, include_retracted=False, **filters):
                # The real container's `full_text` arm delegates here, and this is the
                # delegation the door's pointer relies on. Mirroring it keeps the
                # assertion about the ACCESSOR, not about one hop in between.
                return self._paginated_query(
                    kind=point_kind, skip=offset, limit=limit,
                    include_retracted=include_retracted, **filters)

            def search_knowledge(self, query=None, mode="hybrid", **kw):
                if mode == "full_text":
                    return self._list_knowledge(
                        "claim", point_kind=kw.get("kind"),
                        limit=kw.get("limit") or 20, offset=kw.get("offset", 0),
                        include_retracted=kw.get("include_retracted", False))
                if mode == "tag":
                    return {"results": [], "total": 0, "hasMore": False}
                raise AssertionError(f"unexpected mode {mode!r}")

        monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: _SDK())
        return calls

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 retired query pointer")
    def test_the_exact_read_reaches_the_limited_accessor(self, monkeypatch):
        calls = self._sdk(monkeypatch)
        from tortoise.mcp_server import tortoise_search_knowledge

        tortoise_search_knowledge(mode="full_text", kind="statement", limit=3)
        reached = [name for name, _kw in calls]
        assert "paginated_query" in reached, (
            "the exact read did not reach `_paginated_query` — the accessor that applies "
            f"the LIMIT (#10602); it reached {reached}. `_query` has no LIMIT in its "
            "Cypher, so this is the -32009 shape at the transport bound.")
        assert "query" not in reached, (
            f"the exact read reached the UNBOUNDED accessor: {calls}")
        _name, kw = next((n, k) for n, k in calls if n == "paginated_query")
        assert kw.get("limit") == 3, (
            f"the caller's limit did not reach the accessor: {kw}")

    def test_the_REAL_arm_reaches_the_limited_accessor(self, monkeypatch):
        """⛔ THE REAL SDK, not a double — the assertion above grades the HANDLER half.

        Measured by the gate review: with this class's `_SDK` double in place, reverting
        the SDK's own binding (`TortoiseSDK.search_knowledge`'s `full_text` arm to
        `self._query(...)`, or `list_knowledge`'s claim arm to `_query`) left the tree
        GREEN — the double implements the arm itself, so the accessor choice was decided
        inside the double and reported back by the double's own log. Here a real
        `TortoiseSDK` instance runs the shipped arm with only the two ACCESSORS replaced
        by recorders, so the binding under test is the code's.
        """
        from tortoise.sdk import TortoiseSDK

        reached: list[tuple[str, dict]] = []
        sdk = TortoiseSDK.__new__(TortoiseSDK)
        sdk._query = lambda **kw: (reached.append(("query", kw)), [{"id": "unbounded"}])[1]
        sdk._paginated_query = lambda **kw: (
            reached.append(("paginated_query", kw)),
            {"results": [], "total": 0, "hasMore": False})[1]
        sdk.search_knowledge(mode="full_text", kind="statement", limit=3)
        names = [n for n, _ in reached]
        assert "paginated_query" in names, (
            "the shipped `full_text` arm did not reach `_paginated_query` — the accessor "
            f"that applies the LIMIT (#10602); it reached {names}. `_query` has no LIMIT "
            "in its Cypher, so this is the -32009 shape at the transport bound.")
        assert "query" not in names, f"the arm reached the UNBOUNDED accessor: {reached}"
        _name, kw = next((n, k) for n, k in reached if n == "paginated_query")
        assert kw.get("limit") == 3, f"the caller's limit did not reach the accessor: {kw}"
        assert kw.get("kind") == "statement", (
            f"the caller's kind did not reach the accessor: {kw}")

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 retired query pointer")
    def test_the_bounded_read_is_what_the_retired_pointer_names(self, monkeypatch):
        """The pointer and the arm must agree — a pointer to an unbounded read would
        re-open #10602 for every migrating caller at once."""
        from tortoise.tool_registry import RETIRED_USE_INSTEAD

        pointer = RETIRED_USE_INSTEAD["tortoise_paginated_query"]
        assert pointer.split("(", 1)[0].strip() == "tortoise_search_knowledge"
        assert 'mode="full_text"' in pointer, pointer
        assert "offset=" in pointer and "limit=" in pointer, pointer


# ── 2. a non-string kind is refused, not served as empty (#12582) ────────────────────────


class TestANonStringKindIsRefused:
    """Carried from the archived door to the container in the same batch."""

    @pytest.mark.parametrize("bad", [True, 1, 5, 1.0, ["statement"]])
    def test_a_truthy_non_str_kind_is_refused(self, monkeypatch, bad):
        from tortoise import mcp_server

        calls: list = []

        class _SDK:
            def search_knowledge(self, *a, **kw):  # pragma: no cover - must not run
                calls.append(kw)
                return {"results": [], "total": 0, "hasMore": False}

        monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: _SDK())
        result = mcp_server.tortoise_search_knowledge(kind=bad)
        assert isinstance(result, dict) and "error" in result, (
            f"kind={bad!r} must be REFUSED, not served as {result!r}")
        assert "kind must be a string" in result["error"], result["error"]
        assert calls == [], (
            "the refusal must fire BEFORE any read — a value that cannot match must not "
            f"cost a graph read: {calls}")

    @pytest.mark.parametrize("absent", [False, 0, 0.0, "", None])
    def test_a_falsy_value_still_means_absent_and_is_served(self, monkeypatch, absent):
        """The other half of the contract: "absent" has a shipped spelling and stays
        served, so the refusal above must not widen into it."""
        from tortoise import mcp_server

        calls: list = []

        class _SDK:
            def search_knowledge(self, *a, **kw):
                calls.append(kw)
                return {"results": [], "total": 0, "hasMore": False}

        monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: _SDK())
        result = mcp_server.tortoise_search_knowledge(mode="full_text", kind=absent)
        assert not (isinstance(result, dict) and "error" in result), (
            f"kind={absent!r} is the shipped spelling of 'absent' and must be served: "
            f"{result!r}")
        assert calls, "the read never happened, so 'served' was not measured"


def _mode_args(mode: str) -> dict:
    """The discriminator the arm being exercised actually needs (#15429).

    `tag=` SELECTS the `tag` arm and `kind=` filters the exact read, so each
    enumeration arm refuses the other's discriminator. A fixture that hands
    `tag="t"` to every mode now meets that refusal instead of the arm it meant to
    exercise — which would make the case grade the refusal, not its subject.
    """
    return {"tag": "t"} if mode == "tag" else {}


class TestTheArchivedDoorsDroppedArgsAreRefusedAtTheDestination:
    """#12372 / #12455 carried here from the archived `tortoise_query`.

    The batch that archived the door deleted `test_12372_entity_type_dropped.py` and
    `test_12455_text_filters_dropped.py` on the premise that `search_knowledge` "does
    not accept those arguments". It DOES accept both — `entity_type` is a declared
    parameter and `**filters` takes the rest — so without these cases each defect is
    expressible again, on the surface every migrated caller was pointed at. Measured
    where this class was written: `mode="full_text"`/`"tag"` with
    `entity_type="operator"` served the Points population (`total` 15842 — the #12372
    signature), and `mode="tag"` with `status="live"` returned every tagged row.

    Test doctrine (Class B): each case states the value whose presence makes it fail,
    and the fixture is reached (the read stub records that it ran or did not).
    """

    @staticmethod
    def _probe(monkeypatch):
        """A read-free SDK: the refusal arms must fire before any accessor runs."""
        from tortoise import sdk as sdk_module

        probe = object.__new__(sdk_module.TortoiseSDK)  # no graph: the guard is pure state
        reads: list = []
        probe._list_knowledge = lambda *a, **kw: (  # type: ignore[method-assign]
            reads.append(("list_knowledge", kw))
            or {"results": [], "total": 0, "hasMore": False})
        probe._query_points_by_tag = lambda *a, **kw: (  # type: ignore[method-assign]
            reads.append(("_query_points_by_tag", kw)) or [])
        monkeypatch.setattr(sdk_module, "_ledger_record", lambda *a, **kw: None)
        return probe, reads

    @pytest.mark.parametrize("bad", ["operator", "event", "source", "document"])
    def test_a_non_point_entity_type_is_refused(self, monkeypatch, bad):
        probe, reads = self._probe(monkeypatch)
        with pytest.raises(ValueError, match="cannot be applied on mode="):
            probe.search_knowledge(mode="full_text", entity_type=bad)
        assert reads == [], (
            f"entity_type={bad!r} on mode='full_text' must be REFUSED before the read — "
            f"a non-Point request that reaches the accessor is served as Points with an "
            f"authoritative total (#12372): {reads!r}")

    @pytest.mark.parametrize("bad", ["session", "claim", "bogus"])
    def test_an_unsupported_entity_type_on_tag_is_refused(self, monkeypatch, bad):
        probe, reads = self._probe(monkeypatch)
        with pytest.raises(ValueError, match="cannot be applied on mode="):
            probe.search_knowledge(mode="tag", tag="t", entity_type=bad)
        assert reads == [], (
            f"unsupported entity_type={bad!r} on mode='tag' must be REFUSED before the read: "
            f"{reads!r}")

    @pytest.mark.parametrize(
        "supported", ["operator", "object", "subject", "event", "source", "document", "all"],
    )
    def test_topic_entity_types_are_forwarded_on_tag_arm(self, monkeypatch, supported):
        """#15782 Q4: Topic Concepts attach to all 5 layers plus operator/all filters."""
        probe, reads = self._probe(monkeypatch)
        probe.search_knowledge(mode="tag", tag="t", entity_type=supported)
        assert reads and reads[0][1].get("entity_type") == supported, (
            f"entity_type={supported!r} on mode='tag' must reach _query_points_by_tag: "
            f"{reads!r}")

    @pytest.mark.parametrize("mode", ["full_text", "tag"])
    @pytest.mark.parametrize("stale", [{"text": "x"}, {"page": 2}])
    def test_the_archived_doors_text_and_page_spellings_are_refused(
            self, monkeypatch, mode, stale):
        """The door's `text=`/`page=` are NOT parameters of the destination — left
        unrefused they fall into `**filters` and are applied as PROPERTY filters
        (`n.`text` = $text`), so a migrated caller is served an authoritative empty
        page instead of the text search / page walk they asked for (#6146)."""
        probe, reads = self._probe(monkeypatch)
        # ⛔ The refusal must NAME the argument. Matching only the mode clause let the
        # `tag` halves pass on the sibling `filters`-on-tag condition: with the
        # `dropped += [k for k in ("text","page") …]` line deleted, all four `-tag`
        # cases stayed GREEN while the axis was ungraded (measured by the gate review).
        arg = next(iter(stale))
        # ⛔ THE HEAD CLAUSE, not the whole message: the remedy tail always spells
        # `text=` and `page=` (`` `page=` -> `offset=`; `text=` -> hybrid `query=` ``),
        # so a bare `\b{arg}\b` search is satisfied on EVERY refusal — measured: the
        # deleted `dropped += [k for k in ("text","page") …]` left both `-tag` cases
        # GREEN even after the first attempt at this fix.
        # ⛔ Bounded by the FIRST BACKTICK, not by the em dash: the head clause's
        # separator is pinned by no test, so softening `—` to `-` (one character) made
        # `[^—]*` span the remedy tail again and re-opened exactly this hole (measured
        # by the gate review). The remedy tail is entirely backticked, so a backtick
        # boundary grades the HEAD clause by construction.
        with pytest.raises(ValueError, match=rf"search_knowledge: [^`]*\b{arg}\b"):
            probe.search_knowledge(mode=mode, **_mode_args(mode), **stale)
        assert reads == [], (
            f"{stale!r} on mode={mode!r} must be REFUSED before the read — it is a "
            f"property filter here, not the door's spelling: {reads!r}")

    @pytest.mark.parametrize("mode", ["full_text", "tag"])
    def test_the_point_spelling_and_absence_stay_served(self, monkeypatch, mode):
        """The other half: `entity_type="point"` is the default and an OMITTED value is
        its shipped spelling, so the refusal above must not widen into either."""
        probe, reads = self._probe(monkeypatch)
        for spelling in ("point", "", None):
            probe.search_knowledge(mode=mode, **_mode_args(mode), entity_type=spelling)
        probe.search_knowledge(mode=mode, **_mode_args(mode))
        assert len(reads) == 4, (
            f"the entity_type refusal widened into a served spelling on mode={mode!r}: "
            f"{reads!r}")

    def test_filters_on_the_tag_arm_are_refused(self, monkeypatch):
        probe, reads = self._probe(monkeypatch)
        with pytest.raises(ValueError, match="filters cannot be applied on mode='tag'"):
            probe.search_knowledge(mode="tag", tag="t", status="live")
        assert reads == [], (
            "a filter the tag arm cannot apply must be refused, not dropped: the whole "
            f"tag population would be served as if it had applied (#12455): {reads!r}")

    def test_filters_on_the_full_text_arm_are_forwarded(self, monkeypatch):
        """`list_knowledge` takes `**filters`, so refusing there would be a false block."""
        probe, reads = self._probe(monkeypatch)
        probe.search_knowledge(mode="full_text", status="live")
        assert reads and reads[0][1].get("status") == "live", (
            "the full_text arm forwards filters to `list_knowledge`; a refusal here "
            f"would block a read that works: {reads!r}")

    @pytest.mark.parametrize("mode", ["full_text", "tag"])
    @pytest.mark.parametrize("knob", [{"min_confidence": 0.5}, {"order_by": "date"}])
    def test_the_confidence_and_order_carry_is_pinned(self, monkeypatch, mode, knob):
        """#12500's refusal moved here in the same batch — pinned at last (round 2, P2)."""
        probe, reads = self._probe(monkeypatch)
        with pytest.raises(ValueError, match="cannot be applied on"):
            probe.search_knowledge(mode=mode, **_mode_args(mode), **knob)
        assert reads == [], f"{knob!r} was dropped instead of refused: {reads!r}"

    @pytest.mark.parametrize("mode", ["full_text", "tag"])
    def test_the_confidence_defaults_stay_served(self, monkeypatch, mode):
        probe, reads = self._probe(monkeypatch)
        probe.search_knowledge(mode=mode, **_mode_args(mode), min_confidence=0.0,
                               order_by="relevance")
        assert len(reads) == 1, (
            f"the '#12500 not set' spellings must stay served on mode={mode!r}: {reads!r}")

    # ── #15429: a `query` on an ENUMERATION arm, never dropped ─────────

    @pytest.mark.parametrize("mode", ["full_text", "tag"])
    @pytest.mark.parametrize("dropped_query",
                             ["Fenwicklow deploys staging production", "   "])
    def test_a_query_is_refused_on_the_enumeration_arms(
            self, monkeypatch, mode, dropped_query):
        """#15429: `full_text` used to ACCEPT `query` and never apply it.

        The arm is a delegation to `list_knowledge` (its own docstring says so), so
        the text was dropped and the call enumerated the kind's WHOLE population,
        paging from the start. Measured 2026-12-06 on the hosted graph: a two-hit
        question answered `total: 39360`, with `hasMore: true` as the only hint —
        which reads as "more MATCHES", not "your query was never used". A
        wrong-FULL page is the wrong-empty class inverted, and neither is
        recoverable by the caller.

        The refusal is the arm's OWN declared rule: `min_confidence`/`order_by`/
        `entity_type` were already refused here for the same reason
        (#12500/#12372/#12455). This case exists so `query` cannot slip back out
        of that list.
        """
        probe, reads = self._probe(monkeypatch)
        # ⛔ The HEAD clause, backtick-bounded, for the reason the `text=`/`page=`
        # case above spells out: the remedy tail always contains `query=`
        # (`` `text=` -> hybrid `query=` `` and `` `query=` -> `mode='hybrid'` ``),
        # so a bare `\bquery\b` search is satisfied on every refusal this arm can
        # raise — including the sibling `filters`-on-tag one, which would leave the
        # axis ungraded.
        with pytest.raises(ValueError, match=r"search_knowledge: [^`]*\bquery\b"):
            probe.search_knowledge(query=dropped_query, mode=mode, **_mode_args(mode))
        assert reads == [], (
            f"query={dropped_query!r} on mode={mode!r} must be REFUSED before the "
            f"read — served, it answers the whole population as if the text had "
            f"been applied (#15429): {reads!r}")

    @pytest.mark.parametrize("mode", ["full_text", "tag"])
    def test_the_query_refusal_names_the_mode_that_answers_text(self, monkeypatch, mode):
        """A refusal must carry a fixable third part (docs/ax/ax-principles.md):
        the caller recovers in ONE step, not by guessing."""
        probe, _reads = self._probe(monkeypatch)
        with pytest.raises(ValueError) as exc:
            probe.search_knowledge(query="anything", mode=mode, **_mode_args(mode))
        assert "mode='hybrid'" in str(exc.value), (
            "the refusal did not name the mode that searches text, so the caller "
            f"cannot recover from it: {exc.value}")

    @pytest.mark.parametrize("mode", ["full_text", "tag"])
    @pytest.mark.parametrize("not_set", [None, ""])
    def test_the_not_set_query_spellings_stay_served(self, monkeypatch, mode, not_set):
        """The other half: the refusal must not widen into the ENUMERATION.

        `full_text` is the paged walk the retired `tortoise_paginated_query` sends
        callers to, so refusing a call that carries no text would break the walk.
        """
        probe, reads = self._probe(monkeypatch)
        probe.search_knowledge(query=not_set, mode=mode, **_mode_args(mode))
        assert len(reads) == 1, (
            f"query={not_set!r} is the not-set spelling and must stay served on "
            f"mode={mode!r}: {reads!r}")

    # ── #15429's CLASS, not only its spelling ──────────────────────────

    @pytest.mark.parametrize("mode", ["full_text", "tag"])
    @pytest.mark.parametrize("knob", [
        {"threshold": 0.5},
        {"relationship_filter": "IMPL"},
        {"traversal_path": "p"},
        {"agent": "a"},
        {"topics": ["t"]},
        {"after": "2026-01-01"},
        {"before": "2026-02-01"},
        {"title": "x"},
        {"body": "y"},
        {"repo": "o/r"},
    ])
    def test_the_other_arm_specific_arguments_are_refused_too(self, monkeypatch, mode, knob):
        """#15429 fixed `query`; probing the same two arms found 20 MORE arguments
        accepted-and-dropped. It is the rule this block exists to enforce ("an
        argument that the door REFUSED, or turned into a PROPERTY, must not be
        accepted-and-dropped here"), so the class is closed with the instance:
        a caller who sends `traversal_path=` and is served an UNFILTERED
        population has the wrong-FULL page again, one argument over (#246)."""
        probe, reads = self._probe(monkeypatch)
        with pytest.raises(ValueError, match="cannot be applied on mode="):
            probe.search_knowledge(mode=mode, **_mode_args(mode), **knob)
        assert reads == [], f"{knob!r} was dropped instead of refused: {reads!r}"

    @pytest.mark.parametrize("mode", ["full_text", "tag"])
    def test_each_arm_refuses_the_others_discriminator(self, monkeypatch, mode):
        """`tag=` SELECTS the tag arm and `kind=` filters the exact read, so each
        arm drops the other's — `mode='tag', kind=...` is not a filtered tag read."""
        probe, reads = self._probe(monkeypatch)
        other = {"tag": "t"} if mode == "full_text" else {"kind": "statement"}
        with pytest.raises(ValueError, match="cannot be applied on mode="):
            probe.search_knowledge(mode=mode, **other)
        assert reads == [], f"{other!r} on mode={mode!r} was dropped: {reads!r}"

    @pytest.mark.parametrize("mode", ["full_text", "tag"])
    def test_the_not_set_spellings_of_those_arguments_stay_served(self, monkeypatch, mode):
        """The falsy spellings (`0.0`/`None`/`""`/`[]`) are how a caller's default
        argument list arrives, so the class-completion must not block them — or it
        would refuse the very calls it was meant to protect."""
        probe, reads = self._probe(monkeypatch)
        probe.search_knowledge(
            mode=mode, **_mode_args(mode), threshold=0.0,
            topics=[], agent="", after="", before="", title="", body="",
            repo="", relationship_filter=None, traversal_path=None)
        assert len(reads) == 1, (
            f"the not-set spellings of the arm arguments were refused on "
            f"mode={mode!r} — that is a false block: {reads!r}")


# ── 3. one hop, and the aliases answer through it ────────────────────────────────────────


class TestThePointersAndAliasesResolve:
    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 retired query pointer")
    def test_both_pointers_name_the_container_with_its_discriminator(self):
        from tortoise.tool_registry import RETIRED_USE_INSTEAD, TOOL_REGISTRY

        live = {t.name for t in TOOL_REGISTRY}
        assert "tortoise_query" not in live, (
            "the archived door is advertised again — that reverses an owner ruling, it "
            "does not fix a defect")
        expectations = {
            "tortoise_paginated_query": 'mode="full_text"',
            "tortoise_query_points_by_tag": 'mode="tag"',
        }
        for retired, discriminator in expectations.items():
            pointer = RETIRED_USE_INSTEAD[retired]
            target = pointer.split("(", 1)[0].strip()
            assert target in live, (
                f"{retired} points at {target!r}, which is not a live tool — the caller "
                "lands on a name that does not resolve")
            assert discriminator in pointer, (
                f"{retired}'s pointer {pointer!r} omits {discriminator}: without it the "
                "container's DEFAULT is a different operation, and the migrating caller "
                "would get another answer with no error")

    def test_the_discriminators_the_pointers_name_exist_on_the_container(self):
        """A pointer is only honest if the arm it names is reachable."""
        from tortoise import mcp_server
        from tortoise.sdk import TortoiseSDK

        for sig in (inspect.signature(mcp_server.tortoise_search_knowledge),
                    inspect.signature(TortoiseSDK.search_knowledge)):
            params = set(sig.parameters)
            assert {"mode", "tag", "offset", "limit", "kind"} <= params, (
                f"{sig} no longer carries the arguments both pointers advertise: "
                f"{sorted({'mode', 'tag', 'offset', 'limit', 'kind'} - params)}")

    def test_the_served_alias_reads_the_same_accessor_its_pointer_names(self, monkeypatch):
        """The alias a caller still holds must keep answering — that is what a retired
        name owes (#3883), and the archive deliberately does NOT provide it.

        ⛔ THE ALIAS ANSWERS THROUGH THE **ACCESSOR**, not through the container handler,
        and the handler records why: the row's declared `sdk_method` is `_paginated_query`
        (#4337 reads the first hop, so claiming the container would falsify the cell) and
        `risk="read"` may not advertise a container that can reach a dream write (#4122).
        It also keeps `filters=` working, which the container's MCP spelling cannot accept
        at all. So the property a caller holds — and the one asserted here — is that each
        alias reaches the SAME accessor, with the same arguments, that its pointer's
        `search_knowledge(mode=…)` arm reaches one hop further in. The first version of
        this test asserted the container METHOD and reded against the shipped handler; the
        handler is right and the assertion was wrong, so the assertion moved to the
        property the pointer actually promises: the read survives.
        """
        from tortoise import mcp_server

        seen: list[str] = []

        class _SDK:
            def _paginated_query(self, kind=None, *, skip=0, limit=20, **kw):
                seen.append(f"paginated_query:{kind}")
                return {"results": [], "total": 0, "hasMore": False}

            def _query_points_by_tag(self, tag, *, _record_reads=True):
                seen.append(f"query_points_by_tag:{tag}")
                return [{"id": "t0"}]

        monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: _SDK())
        assert mcp_server.tortoise_paginated_query(kind="statement")["hasMore"] is False
        assert mcp_server.tortoise_query_points_by_tag("pricing") == [{"id": "t0"}]
        assert seen == ["paginated_query:statement", "query_points_by_tag:pricing"], (
            "each alias must reach the accessor its pointer's arm reaches, in order: "
            f"{seen}")

    def test_the_alias_keeps_its_own_non_string_kind_refusal(self, monkeypatch):
        """`tortoise_paginated_query` is the caller-facing spelling of the same read, so
        the #12582 guard must survive on it too — it sits in the alias AND in the
        container, and neither may be dropped as 'the other one has it'."""
        from tortoise import mcp_server

        result = mcp_server.tortoise_paginated_query(kind=True)
        assert isinstance(result, dict) and "error" in result, result
        assert "kind must be a string" in result["error"], result["error"]


# ── 4. the alias kept the door's `filters=` CONTRACT (#11609 P12 review, finding 1) ──────


class TestTheDeprecatedAliasKeepsTheDoorsFilterContract:
    """`tortoise_paginated_query` is the one live door that still takes `filters=`.

    The archived `tortoise_query` did three things with that dict before it reached
    `_paginated_query`, in this order: promote `include_retracted` out of it into the
    parameter, drop the SDK's private switches (`_public_filters`, #7983), refuse a
    reserved key with a structured message. The first draft of the alias's re-pointed body
    spread the RAW dict instead, and the review measured what that costs on a live,
    `http_policy=True` tool: a bare `TypeError` for `include_retracted` and for
    `kind`/`skip`/`limit`, the read ledger switch passed through as a property filter
    (the #6146 wrong-empty class), and a malformed payload silently read as "no filters".

    Each case below fails on that draft, and they fail for different reasons on purpose —
    a single "it does not crash" assertion would pass on a body that dropped the filters
    silently, which is the defect next door.
    """

    def _sdk(self, monkeypatch):
        from tortoise import mcp_server

        calls: list[dict] = []

        class _SDK:
            def _paginated_query(self, kind=None, *, skip=0, limit=20,
                                 include_retracted=False, **filters):
                calls.append({"kind": kind, "skip": skip, "limit": limit,
                              "include_retracted": include_retracted,
                              "filters": dict(filters)})
                return {"results": [], "total": 0, "hasMore": False}

        monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: _SDK())
        return calls

    def test_a_property_filter_still_reaches_the_accessor(self, monkeypatch):
        from tortoise import mcp_server

        calls = self._sdk(monkeypatch)
        mcp_server.tortoise_paginated_query(filters={"status": "live"})
        assert calls and calls[0]["filters"] == {"status": "live"}, calls

    def test_include_retracted_in_the_dict_is_promoted_not_a_duplicate_keyword(
            self, monkeypatch):
        """Base honoured the intent; the raw spread raised
        `TypeError: _paginated_query() got multiple values for keyword argument
        'include_retracted'` — a raise, before `_safe` could answer a refusal."""
        from tortoise import mcp_server

        calls = self._sdk(monkeypatch)
        out = mcp_server.tortoise_paginated_query(filters={"include_retracted": True})
        assert not (isinstance(out, dict) and "error" in out), out
        assert calls, "the read never happened — the promotion dropped the call"
        assert calls[0]["include_retracted"] is True, (
            f"the caller's tombstone intent was not promoted: {calls[0]}")
        assert "include_retracted" not in calls[0]["filters"], calls[0]

    def test_an_explicit_true_wins_over_the_dict_value(self, monkeypatch):
        """#888's precedence, carried: an explicit `include_retracted=True` is the caller's
        word and a `False` inside the dict cannot turn it off.

        ⚠️ It is ONE-WAY, and that is the restored contract rather than a gap in it: the
        parameter's default is `False`, so "explicitly False" and "omitted" are the same
        value at this binding — the door promotes the dict's value unless the parameter is
        already True. Stated because the archived handler's comment ("explicit param
        wins") reads stronger than the code it sits on, and a test asserting the stronger
        reading reds against the real behaviour."""
        from tortoise import mcp_server

        calls = self._sdk(monkeypatch)
        mcp_server.tortoise_paginated_query(include_retracted=True,
                                            filters={"include_retracted": False})
        assert calls[0]["include_retracted"] is True, calls[0]
        assert "include_retracted" not in calls[0]["filters"], calls[0]

    @pytest.mark.parametrize("key", ["kind", "skip", "limit"])
    def test_a_reserved_filter_key_is_refused_not_a_duplicate_keyword(
            self, monkeypatch, key):
        from tortoise import mcp_server

        calls = self._sdk(monkeypatch)
        out = mcp_server.tortoise_paginated_query(filters={key: 1})
        assert isinstance(out, dict) and "error" in out, (
            f"filters={{{key!r}: 1}} must answer the documented refusal, not "
            f"{out!r}")
        assert "Reserved filter key" in out["error"], out["error"]
        assert calls == [], (
            "the refusal must fire BEFORE the read — a collision is a caller error, "
            f"never a query: {calls}")

    def test_the_read_ledger_switch_cannot_be_set_from_the_filter_dict(
            self, monkeypatch):
        """#7983 on this door: `_record_reads` is an SDK switch, not a property. Left in
        the dict it became a property filter, so the page came back EMPTY (`total: 0`)
        with no error — a caller-controlled switch on a measurement, and the #6146
        wrong-empty shape on a served read."""
        from tortoise import mcp_server

        calls = self._sdk(monkeypatch)
        mcp_server.tortoise_paginated_query(
            filters={"_record_reads": False, "status": "live"})
        assert calls, calls
        assert "_record_reads" not in calls[0]["filters"], (
            f"the private switch was forwarded as a property filter: {calls[0]}")
        assert calls[0]["filters"] == {"status": "live"}, calls[0]

    def test_a_malformed_filter_payload_is_a_typeerror_not_a_silent_drop(self):
        """A string that is not JSON used to pass `_parse` through and be read as "no
        filters" — the whole collection returned as if the filter had been applied."""
        from tortoise import mcp_server

        with pytest.raises(TypeError):
            mcp_server.tortoise_paginated_query(filters="not json at all")


# ── 5. no text a client reads may name a name that resolves NOWHERE (findings 3 + 4) ─────


class TestNoServedTextNamesAnArchivedDoor:
    """A served pointer to an ARCHIVED name is a call the client cannot make and no shim
    can answer — the archived name is in NEITHER registry, which is exactly why the
    #9664 guard (keyed on `RETIRED_TOOL_REGISTRY`) could not see it.

    This guard is DERIVED from `archive/MANIFEST.json`, so the next archive is covered
    without anyone remembering to list it, and it reads BOTH halves a model consumes: the
    server instructions sent on `initialize`, and every served `description` — including
    the RETIRED rows, because `build_retired_tools` advertises `spec.description` too.

    Measured before this fix: `_MCP_INSTRUCTIONS` named `tortoise_query` (archived) and
    `tortoise_search`'s description recommended it by name.
    """

    TOKEN = re.compile(r"tortoise_[a-z0-9_]+")

    def _archived(self) -> set[str]:
        from tools import archive_surface as arch

        names = {e["symbol"] for e in arch.load_manifest()["entries"]
                 if e["kind"] == arch.MCP_TOOL}
        # Non-vacuity: the population is the manifest, so make sure it is not empty and
        # that the batch this file is about is IN it — otherwise a manifest that lost its
        # rows would make every assertion below pass over nothing.
        assert names, "no mcp-tool rows in archive/MANIFEST.json — this guard is vacuous"
        assert "tortoise_query" in names, sorted(names)
        return names

    def _named(self, text: str | None, archived: set[str]) -> set[str]:
        """Whole-token hits only: `tortoise_query` is a PREFIX of
        `tortoise_query_points_by_tag`, which is LIVE, and a substring test would report
        the live name as a hit (the #9664 prefix artifact)."""
        return set(self.TOKEN.findall(text or "")) & archived

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 archived-door text matcher")
    def test_the_matcher_reads_whole_names_not_prefixes(self):
        archived = self._archived()
        assert self._named("use tortoise_query(kind=...) now", archived) == {
            "tortoise_query"}
        assert self._named("use tortoise_query_points_by_tag('x')", archived) == set(), (
            "the live tag alias is reported as an archived name — the matcher is reading "
            "prefixes, not names")

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 archived-door text matcher")
    def test_the_initialize_instructions_name_no_archived_tool(self):
        from tortoise import mcp_server

        named = self._named(mcp_server._MCP_INSTRUCTIONS, self._archived())
        assert named == set(), (
            "the MCP `initialize` instructions tell every client to call a tool that "
            f"resolves nowhere: {sorted(named)}. A name archived in #11609 has no shim — "
            "point at its live destination instead")

    def test_no_served_description_names_an_archived_tool(self):
        from tortoise import tool_registry as tr

        archived = self._archived()
        measured = {}
        for tool in (*tr.TOOL_REGISTRY, *tr.RETIRED_TOOL_REGISTRY):
            named = self._named(getattr(tool, "description", None), archived)
            if named:
                measured[tool.name] = sorted(named)
        assert measured == {}, (
            "these served tool descriptions recommend an ARCHIVED name, which no client "
            f"can call and no shim answers: {measured!r}. Fix the description — do not "
            "widen this guard silently")

    @staticmethod
    def _a_retired_handler():
        """A shim's ORIGINAL handler: FastMCP refuses `*args`, so it takes no arguments."""
        return {}

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 retired registry")
    def test_the_retired_rows_are_in_scope_because_their_descriptions_are_served(self):
        """The half that made finding 4 invisible: `tortoise_search` is RETIRED, and
        `build_retired_tools` still advertises its `description` — the sdist does not
        stop being served because the row moved to the retired registry."""
        from tortoise import mcp_server
        from tortoise import tool_registry as tr

        retired = {t.name: t for t in tr.RETIRED_TOOL_REGISTRY}
        assert "tortoise_search" in retired, (
            "the row this guard was written for left the retired registry — re-measure "
            "the population rather than deleting this assertion")
        shims = mcp_server.build_retired_tools(
            tr.RETIRED_TOOL_REGISTRY, {n: self._a_retired_handler for n in retired})
        served = shims["tortoise_search"]
        assert retired["tortoise_search"].description in served.description, (
            "the shim no longer advertises the retired row's own description — if that "
            "changes, this guard's retired-row arm must be re-measured, because the "
            "defect it covers (a served description naming an archived name) would then "
            "have no carrier")


class TestEveryDocExampleOfTheDestinationCallsItWithAKeywordItHas:
    """The failure this pins: this batch's own doc examples named the destination with
    `point_kind=`, which is a parameter of `tortoise_list_knowledge`, not of
    `tortoise_search_knowledge` — so the call the docs taught was refused at the wire
    (`Unexpected keyword argument`), the "the argument does not reach the destination"
    class this batch exists to close, reintroduced by the fix itself. Nothing read those
    examples, so they shipped.

    ⛔ THE SUBJECTS ARE DISCOVERED, NOT DECLARED. Two earlier cuts of this guard shipped a
    two-document list, and the second one was inert on one of the two: it matched only the
    parenthesised call form, so `client/README.md`'s CLI/JSON example contributed zero
    kwargs and the single global floor was met by the other document (measured by the gate
    review — restoring `point_kind=` there left this test green). A declared list has the
    same failure one step later: a document added to the tree is simply not graded. So the
    walk below takes every `.md` under the docs/client/skills roots that NAMES the door, and
    a document that shows an example shape but yields no kwargs reds instead of passing.
    """

    DOOR = "tortoise_search_knowledge"
    ROOTS = ("docs", "client", "website/apps/dashboard/public/skills")

    @classmethod
    def _documents(cls, root):
        for base in cls.ROOTS:
            for path in sorted((root / base).rglob("*.md")):
                text = path.read_text(encoding="utf-8")
                if cls.DOOR in text:
                    yield path.relative_to(root).as_posix(), text

    @staticmethod
    def _kwargs_in(excerpt):
        """`(kwargs, is_an_example_shape)` for one occurrence of the door.

        ⛔ The SHAPE test is what makes the per-document floor honest: a bare mention —
        "`tortoise_search_knowledge` (\"decision reversal …\") returned …", which the
        support-drift doc carries — is prose, not an example, and must not be graded as a
        document whose examples this parser failed to read. A parenthesised body counts as
        an example only when it carries a `=` (a kwarg list), and a brace only when it
        parses to a non-empty object.
        """
        import json
        import re

        # ⛔ THE FIRST BRACKET AFTER THE NAME, not the first CHARACTER: the client's own
        # spelling is `call_tool("tortoise_search_knowledge", {"mode": …})`, whose tail
        # begins `", {` — the first cut tested only for a LEADING `(`/`{`, so that
        # spelling returned "not an example" and an undeclared kwarg there shipped green
        # (measured by the gate review).
        # ⛔ ADJACENCY, not `find`-anywhere: a bare mention in a table cell
        # (`| … | tortoise_search_knowledge | **PASS** | 915 ms | list[5] …`) would
        # otherwise adopt whatever bracket comes next in the window and be graded as an
        # example — the false-BLOCK twin of the false pass this parser was fixed for.
        # An example is the name followed by `(`, `{`, or a quote/comma then either.
        tail = excerpt
        m = re.match(r"\s*[`'\"]?\s*[,:]?\s*[`'\"]?\s*([({])", tail)
        if not m:
            return [], False
        tail = tail[m.start(1):]
        if tail.startswith("("):
            body = tail[1:].split(")", 1)[0]
            return re.findall(r"([a-z_][a-z0-9_]*)\s*=", body), "=" in body
        depth, end = 0, len(tail)
        for i, ch in enumerate(tail):
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        try:
            keys = [k for k in json.loads(tail[:end])]
        except json.JSONDecodeError:
            return [], True  # a brace that will not parse IS an example we cannot read
        return keys, bool(keys)

    def test_the_shape_classifier_reads_an_example_and_rejects_a_bare_mention(self):
        """⛔ THE CLASSIFIER ITSELF, pinned on the four spellings that decided its shape.

        The per-document floor above can only fire for a document whose EVERY mention is
        a non-example, and no such document exists in this tree — so the classifier was
        graded by nothing: reverting it to either earlier form (find-anywhere, or
        leading-bracket-only) left the whole gate green (measured by the gate review).
        These four cases are what make the difference observable: the table cell and the
        prose parenthetical must NOT be examples (the false-BLOCK twin), and the client's
        `call_tool("…", {…})` spelling and the paren form must be (the false-PASS half).
        """
        cls = type(self)
        assert cls._kwargs_in(
            " | **PASS** | 915 ms | list[5] of dict{id, …} |") == ([], False), (
            "a bare mention in a table cell must not read as an example — otherwise the "
            "document is graded on whatever bracket happens to follow it")
        assert cls._kwargs_in('( "decision reversal …") returned the') == ([], False), (
            "a prose parenthetical is not an example, and must not enter the graded set")
        assert cls._kwargs_in(', {"mode": "tag", "point_kind": "claim"})') == (
            ["mode", "point_kind"], True), (
            "the client's `call_tool(\"<door>\", {...})` spelling must be read — an "
            "undeclared kwarg there shipped green under the leading-bracket-only parser")
        assert cls._kwargs_in('(mode="full_text", kind="statement")') == (
            ["mode", "kind"], True), "the parenthesised call form must be read"

    def test_the_doc_examples_use_only_kwargs_the_door_declares(self):
        import inspect
        import re
        from pathlib import Path

        from tortoise import mcp_server

        params = inspect.signature(getattr(mcp_server, self.DOOR)).parameters
        root = Path(__file__).resolve().parents[1]
        graded: dict[str, list[str]] = {}
        shaped: dict[str, int] = {}

        for rel, text in self._documents(root):
            names: list[str] = []
            shapes = 0
            for m in re.finditer(re.escape(self.DOOR), text):
                found, is_shape = self._kwargs_in(text[m.end():m.end() + 400])
                shapes += 1 if is_shape else 0
                names += found
            if shapes:
                graded[rel] = names
                shaped[rel] = shapes

        assert len(graded) >= 2, (
            f"only {len(graded)} document(s) were read as naming {self.DOOR} with an example "
            "shape — the walk has stopped matching the tree (a no-op gate, not a clean map)")
        for rel, names in graded.items():
            assert names, (
                f"{rel}: {shaped[rel]} example shape(s) of {self.DOOR} were found but NO "
                "kwargs could be read from them — the document's spelling has drifted away "
                "from this parser, so this arm grades nothing for it (a no-op gate). "
                "Re-point the parser or fix the document.")
            for name in names:
                assert name in params, (
                    f"{rel}: an example passes {name}= to {self.DOOR}, which does not declare "
                    f"it (it declares {', '.join(params)}). The call the document teaches is "
                    "refused at the wire, and nothing else reads it.")
        total = sum(len(v) for v in graded.values())
        assert total >= 30, (
            f"only {total} example kwargs were read across {len(graded)} documents — this "
            "tree carries well over a hundred, so the parser has stopped matching them")
