"""#4122 — the registry's single `risk` axis and the hints/permissions derived from it.

Owner ruling (2026-10-21): a tool is classified by the caller's PERCEIVED RISK,
not by whether its handler happens to write. `ToolDefinition` therefore carries
ONE declaration, `risk`, and everything else is derived::

    risk: read | maintenance | write | destructive | admin
       ├─ writes  (needs graphs:write)  ← write | destructive | admin
       ├─ readOnlyHint                  ← read
       └─ idempotentHint                ← maintenance (or an explicit `idempotent`)

These tests exist so the derivation cannot rot back into two independent fields:

* the hints a client SEES must agree with the tier, for every served entry;
* the permission the scope gate READS must agree with the tier;
* the three read-through tools (`get_confidence`, `compute_confidence`,
  `packs_list`) must stay callable with `graphs:read` AND stop claiming
  `readOnlyHint: true` — the hint is what clients auto-approve on, and a wrong
  one is the actual defect the issue named.

Each property is asserted twice: over the real served registry (so a drifted
entry fails), and against a deliberately-broken entry (so the assertion is not
a tautology that would keep passing if the property were deleted).
"""
from __future__ import annotations

import dataclasses
import re
from pathlib import Path

import pytest

from tortoise.tool_registry import (
    MAINTENANCE_TIER,
    RETIRED_TOOL_REGISTRY,
    RISK_TIERS,
    TOOL_REGISTRY,
    WRITE_RISK_TIERS,
    ToolDefinition,
    _ro,
    _rw,
    annotations_for_risk,
    get_write_tool_names,
)

#: The tools the #4122 ruling is about. They refresh stored state, so they are
#: not pure reads; they keep a read permission, so they are not writes.
#: ⛔ Counts are NOT the pin, the names below are: `tortoise_packs_list` was the third
#: and is ARCHIVED (`archive/mcp-tools/b1-removed-no-destination/`), #11609 Phase 2 then
#: added the four containers that reach a declared read-through writer, and #12951 added
#: `tortoise_provenance`. The RULING is unchanged — a maintenance entry is not a read
#: and must not claim `readOnlyHint`.
MAINTENANCE_TOOLS = (
    # #3883/#4282: the retired door keeps its entry (served() includes the shims).
    "tortoise_get_confidence",
    "tortoise_compute_confidence",
    # #11609 Phase 2 — the containers that absorbed the confidence/topic reads are
    # all "refreshes stored state, still callable by a `graphs:read` key": each
    # recomputes or re-derives on read rather than serving a stored answer.
    "tortoise_check_confidence",
    "tortoise_list_knowledge",
    "tortoise_search_knowledge",
    # #12951 fresh-context review (ISSUE 1): the retired `tortoise_provenance` door
    # answers the chain through `check_confidence`, whose claim arm reaches
    # `get_confidence` — whose lazy-consistency path DREAMS a dirty root
    # (`SET n.confidence`). It declared `read`, so its #3883 shim shipped
    # `readOnlyHint: true` over a `graphs:read` call that writes. It is the same
    # writer as the two rows above, reached through one more hop.
    "tortoise_provenance",
)


def served() -> list[ToolDefinition]:
    """Every entry the server can resolve — live plus retired (#3883)."""
    return [*TOOL_REGISTRY, *RETIRED_TOOL_REGISTRY]


def read_hint_violations(entries) -> list[str]:
    """`readOnlyHint` must be True exactly for `risk == "read"`.

    `maintenance` is the state that used to be unrepresentable: a tool that
    refreshes stored state (`readOnlyHint: false`, correctly) yet must remain
    callable by a `graphs:read` key. Anything else that claims to be read-only
    is the #4122 defect; anything that writes and claims to be read-only is the
    #4474/#4170 defect.
    """
    out: list[str] = []
    for e in entries:
        if e.annotations is None:
            out.append(f"{e.name}: no annotations at all")
            continue
        if (e.annotations.read_only_hint is True) != (e.risk == "read"):
            out.append(
                f"{e.name}: readOnlyHint={e.annotations.read_only_hint} disagrees "
                f"with risk={e.risk!r} (#4122)")
    return out


def writes_violations(entries) -> list[str]:
    """`writes` (i.e. "needs graphs:write") must be True exactly for the writing
    tiers — the permission and the tier are one statement."""
    out: list[str] = []
    for e in entries:
        if bool(e.writes) != (e.risk in WRITE_RISK_TIERS):
            out.append(
                f"{e.name}: writes={e.writes} disagrees with risk={e.risk!r} "
                f"(#4122: writing tiers are {sorted(WRITE_RISK_TIERS)})")
    return out


class TestTheRiskAxis:
    def test_every_served_entry_declares_a_known_tier(self):
        entries = served()
        assert entries, "served registry is empty — the checks would be vacuous"
        unknown = {e.name: e.risk for e in entries if e.risk not in RISK_TIERS}
        assert unknown == {}, f"entries with an unknown risk tier: {unknown}"

    def test_every_tier_is_enumerated(self):
        """Every tier has an enumerated census — no tier can quietly widen.

        `write`, `destructive`, `admin` and `maintenance` are pinned BY NAME (the
        three tests above/below); the reading tiers are pinned by COUNT here, so a
        new `read` tool is a deliberate act rather than a line that just appears.
        Written as explicit numbers, not as a re-derived `len(x) == len(x)`: the
        only thing this test may assert is a figure no code path can recompute.
        """
        reading = {e.name for e in served() if e.risk in ("read", MAINTENANCE_TIER)}
        # Two recorded moves land on this pin together, and the merged figure is the
        # only one both of them imply:
        #   #4282 (this change) — `tortoise_graph_overview` joins as a `read` (+1) while
        #   the FIVE names it absorbed retire, so the SERVED set (live + retired shims)
        #   grows by exactly the one new entry: 99 -> 100, reading-eligible 51 -> 52.
        #   #4282 Phase 3.2 (main) — removed TWO reading tools (`tortoise_onboarding_state`
        #   and `tortoise_onboarding_github_status`, the tenant-visible reads the owner's
        #   2026-09-22 ruling rehomed) without adding a name: 100 -> 95 served, 52 -> 50.
        # Neither side's own figure is the answer: 95 and 50 is.
        #   #11609 batch 1 — FOUR names left the SERVED registry (not retired-forward:
        #   `tortoise_analyze` (read), `tortoise_packs_list` (maintenance),
        #   `tortoise_backfill_v25` (destructive) and `tortoise_pack_install` (admin) were
        #   ARCHIVED), so 95 -> 91 served and the reading-eligible population 50 -> 48
        #   (47 read + 3 maintenance -> 46 read + 2 maintenance). The other two left the
        #   writing side: `tortoise_backfill_v25` (destructive) and `tortoise_pack_install`
        #   (admin).

        #   #4282 Phase 2, lane B (this change) — retires FOURTEEN doors into SIX
        #   containers. That does NOT shrink the SERVED census: a retired door stays SERVED as a shim
        #   (`RETIRED_TOOL_REGISTRY`), and `served()` is live + retired by definition. What
        #   moves the figure is the net of the two populations: live 68 -> 60
        #   (68 - 14 retired + 6 containers) and retired 23 -> 37 (23 + 14), so
        #   91 -> 97 = 91 + 6 — exactly the six containers, which is the arithmetic a
        #   reader can check against the two registry lengths.
        #   The READING population is 48 after lane B (46 read + 2 maintenance): none of
        #   lane B's six containers reads — four are `destructive` and two are `write` — so
        #   that batch redistributed the WRITING census only.
        #   #11609 lane C then added ONE reading-eligible container, `tortoise_check_connection`
        #   (tier `read`), and five writing ones, so 48 -> 49 at ITS head.
        #   THIS re-cut composes all four batches, so the reading census is the COMPOSITION,
        #   not lane C's number: this PR's five READ/QUERY container doors are all
        #   reading-tier (`tortoise_search_knowledge`, `tortoise_list_knowledge`,
        #   `tortoise_check_confidence`, `tortoise_explore_connections`,
        #   `tortoise_review_link_candidates`; `tortoise_graph_overview` was already live),
        #   so 49 + 5 = 54 here, and the served census is 48 live + 60 retired = 108 (the
        #   retired doors stay SERVED as shims and keep their tier, so a retirement MOVES a
        #   row between these two halves and leaves the TOTAL unchanged — which is why the
        #   total cannot notice a stale split, and this line has to state both halves).
        # #11609 lane P7: the served census is 112 (39 live + 73 shims), and the READING
        # half 56 — `tortoise_poll_events` replaces `tortoise_events_poll` one-for-one and
        # `tortoise_get_historical_knowledge` adds one read, while `tortoise_link_entities`
        # (write) and `tortoise_delete_knowledge` (destructive) join the writing half. The
        # RETIRED declarations keep their tiers, so a retirement moves a row between the
        # halves and leaves the total unchanged — except that P7 ADDS four rows: 108 + 4 = 112.
        # #11609 lane P12 ARCHIVES its doors instead of retiring them FORWARD, and that is
        # the one departure: an archived name leaves the SERVED census entirely (no shim,
        # no tier). `tortoise_org_create` (tier `admin`, writing half) took the served total
        # 112 -> 111 and left the reading half at 56; then `tortoise_query` (tier `read`)
        # took it 111 -> 110 AND the reading half 56 -> 55. The reading half moves for the
        # first time in this chain, which is exactly why both halves are stated: a
        # retirement MOVES a row between halves, an ARCHIVE REMOVES one.
        # ⛔ #14919: 110 -> 109 — `tortoise_ingest` (tier `write`) ARCHIVED, so it leaves the
        # SERVED census and the WRITING half; the READING half is untouched at 55. Same
        # arithmetic as the two archives above, third time.
        # ⛔ #15147 S9: 109 -> 110 — the FIRST entry in this chain that ADDS a row rather
        # than removing one. `tortoise_rank_options` is tier `read` (it returns an ordering
        # and writes nothing), so BOTH halves move: served +1, reading 55 -> 56.
        assert len(reading) == 56, sorted(reading)
        assert len(served()) == 110, sorted(e.name for e in served())

    def test_the_destructive_set_is_pinned_by_name(self):
        """`destructive` means "removes or overwrites user-authored state".

        Pinned by name because the count alone let a review finding through: five
        rows that overwrite (supersede moves every edge off the old point,
        invalidate/promote_point write a terminal status, dream rewrites stored
        confidence graph-wide, backfill_v25 rewrites every node's schema) were
        first tiered `write`, which silently removed the client's
        `destructiveHint` confirmation for them.

        The identity-upsert family joined them for the same reason one step
        further out: a bare repeat call applies the CALLER'S props over a node
        that already exists (`_persist_extra_props` runs ON MATCH), which is the
        same overwrite basis `tortoise_update` is in this tier for. The
        FABRICATED-DEFAULT half of that finding — the door sending
        `subjectKind`/`objectKind` `"other"` when the caller named no kind — is
        FIXED (#9572), so the discriminator is no longer the reason; re-deriving
        the tier from #4122's axis now that the clobber is gone is a separate
        classification question.
        """
        # A tool belongs here whenever a REPEAT or a WRAPPER call reaches an
        # overwrite: `mitigate_operator` re-runs `update_point` +
        # `set_point_baseline` on its idempotent path, `index_sessions` is a thin
        # wrapper over the corpus re-index, and `mine_conversations` wraps the
        # same re-ingest before mining it.
        destructive = {e.name for e in served() if e.risk == "destructive"}
        assert destructive == {
            # the delete family — their own descriptions say "cannot be undone".
            # #11609 lane P7: the KEPT entry now carries the approved target's own spelling
            # (`tortoise_delete_knowledge`, row 18); `tortoise_delete` is its forward entry
            # and keeps its tier, because a retired door stays SERVED.
            "tortoise_delete_knowledge",
            "tortoise_delete", "tortoise_delete_point", "tortoise_delete_entity",
            # removal from default retrieval
            "tortoise_retract_point",
            # in-place overwrite of user-authored properties
            "tortoise_update", "tortoise_update_point", "tortoise_update_entity",
            "tortoise_annotate_operator", "tortoise_operator_action",
            "tortoise_set_point_baseline", "tortoise_assess_source",
            "tortoise_set_source_tier", "tortoise_mitigate_operator",
            # identity upsert that re-applies a LIBRARY DEFAULT over a
            # user-authored discriminator (#9572)
            "tortoise_create_subject", "tortoise_create_object",
            "tortoise_create_entity",
            # terminal status writes / replacement
            "tortoise_supersede", "tortoise_invalidate", "tortoise_promote_point",
            # whole-graph rewrites
            "tortoise_dream",
            # #11609 Phase 2 containers — each carries the tier of the writer it IS, and
            # each inherits the confirmation its retired doors carried: `update_knowledge`
            # overwrites user-authored props (`update_point`/`update_entity`),
            # `supersede_knowledge` moves every edge off the old point (`supersede`),
            # `adjust_relationship` re-runs `update_point` + `set_point_baseline` on its
            # mitigate path (`mitigate_operator`/`operator_action`), and
            # `refresh_confidence` rewrites stored confidence graph-wide (`dream`).
            "tortoise_update_knowledge", "tortoise_supersede_knowledge",
            "tortoise_adjust_relationship", "tortoise_refresh_confidence",
            # bulk re-ingest that rewrites an existing corpus' stored rows
            "tortoise_index_files", "tortoise_ingest_corpus",
            "tortoise_index_sessions", "tortoise_mine_conversations",
            # #11609 lane C: the five containers the retired doors were absorbed
            # into. Four inherit the destructive basis (each re-ingests / rewrites
            # rows the call did not name); the fifth, `register_source`, is
            # ADDITIVE and sits in the `write` pin below.
            "tortoise_index_sources_from_directory",
            "tortoise_mine_knowledge_from_directory",
            "tortoise_mine_knowledge_from_session",
            "tortoise_manage_source_trust",
        }, sorted(destructive)

    def test_the_admin_set_is_pinned_by_name(self):
        """`admin` = changes what the product DOES for the org/graph/install."""
        admin = {e.name for e in served() if e.risk == "admin"}
        assert admin == {
            "tortoise_onboarding_session_recording",  # org-wide recording
            "tortoise_graph_set_recording",   # per-graph recording override
            "tortoise_manage_sources",        # enable/disable sources
        }, sorted(admin)

    def test_the_write_set_is_additive_only(self):
        """The `write` tier is pinned by name too — it must contain nothing that
        REMOVES a row or rewrites a row the call did not name, because that is the
        distinction from `destructive` and what makes `destructiveHint: false` an
        honest claim for these rows.

        It may, however, apply the caller's own property to the row the call
        identifies (`create_source` sets `credibilityTier`). "Additive" must not
        be read as "cannot change anything" — but a call that stores a value the
        caller never supplied is NOT this tier, which is why the identity-upsert
        family (`create_subject` / `create_object` / `create_entity`, #9572) sits
        in `destructive` — see the tier axis in `tortoise/tool_registry.py`.

        `tortoise_get_source_reliability` is here deliberately: it ADDS a cache
        row but is a declared writer on main, so a `graphs:read` key cannot call
        it today — demoting it to `maintenance` would hand read keys a new tool,
        which is a surface change, not a classification.

        `tortoise_onboarding_github_index` is here deliberately too: it starts a
        background index of external GitHub content (new rows, no user-authored
        row rewritten), so it is additive rather than a corpus re-ingest.
        """
        writes = {e.name for e in served() if e.risk == "write"}
        assert writes == {
            "tortoise_approve_merge", "tortoise_checkpoint",
            "tortoise_create_document", "tortoise_create_edge",
            "tortoise_create_event", "tortoise_create_operator",
            "tortoise_create_point", "tortoise_create_source",
            "tortoise_diary_write",
            "tortoise_file_decision", "tortoise_file_human_approval",
            "tortoise_get_source_reliability",
            # ⛔ `tortoise_ingest` LEFT this set in #14919 — ARCHIVED, not reclassified.
            # Its tier is preserved in the archive row
            # (`archive/mcp-tools/b13-last-door/tortoise_ingest.py`, `risk="write"`), so
            # the classification is still readable; what is gone is the SURFACE row. The
            # destination (`POST /v1/graphs/{graph_id}/ingest`) is a route, not a tiered
            # tool — its write permission is the route's own `graphs:write` dependency.
            "tortoise_onboarding_github_index",
            "tortoise_session_capture",

            # #11609 Phase 2 containers — additive in the same sense as the rows above:
            # `write_question` appends a question row (`create_point` family) and
            # `record_decision` appends a decision row (`file_decision`), and neither
            # rewrites a row the call did not name.
            "tortoise_write_question", "tortoise_record_decision",
            # #11609 lane C (SOURCES/MINE/SESSION): `register_source` creates the source
            # row the caller names and stores only the caller's own `credibilityTier` —
            # it rewrites no row the call did not name, which is why it is the fifth
            # container and the only one of those five that is ADDITIVE (the other four
            # re-ingest a corpus and sit in the destructive pin above).
            "tortoise_register_source",
            # #11609 lane P7 (row 19): `link_entities` is ADDITIVE in the same sense —
            # it writes the edge/operator the caller names and rewrites no row the call
            # did not name. Its two absorbed doors (`create_edge`, `create_operator`)
            # keep their tiers as SERVED shims, so both spellings are in this census.
            "tortoise_link_entities",
        }, sorted(writes)

    def test_the_maintenance_tier_is_exactly_the_ruling(self):
        """Pinned by name: permissioning a tool as read-while-it-writes is a
        deliberate act, never something a new entry may do by accident."""
        maintenance = {e.name for e in served() if e.risk == MAINTENANCE_TIER}
        assert maintenance == set(MAINTENANCE_TOOLS), sorted(maintenance)

    def test_a_typo_in_a_tier_fails_at_construction(self):
        """`risk="read-only"` must NOT fall back to a read — an under-classified
        writer served as a read is the #4170 failure mode."""
        with pytest.raises(ValueError, match="unknown risk"):
            ToolDefinition(name="tortoise_probe_typo", id="surface.probe.typo",
                           description="probe", risk="read-only",
                           http_policy=False, sdk_method="")

    def test_risk_is_required_and_the_removed_fields_are_not_passable(self):
        """The derivation is STRUCTURAL: `risk` has no default, and
        `annotations` / `writes` are properties, so neither the drift nor a
        fail-open omission can come back by edit.

        A default of `read` would fail OPEN — `readOnlyHint: true` (client
        auto-approve) plus `writes: false` (`graphs:read` reaches it) — so
        omitting the axis must be as loud as omitting `annotations` was before
        #4122. Carried over from #9573's cycle-1 P1 pin when the two
        implementations of the axis were merged (it pinned the same three
        constructions against its `field(init=False)` shape).
        """
        base = dict(name="tortoise_probe_bare", id="surface.probe.bare",
                    description="probe", http_policy=True, sdk_method="_query")
        with pytest.raises(TypeError):
            ToolDefinition(**base)  # no `risk` at all — must not default to read
        with pytest.raises(TypeError):
            ToolDefinition(**base, risk="read", writes=True)  # removed field
        with pytest.raises(TypeError):
            ToolDefinition(**base, risk="read", annotations=_ro())  # removed field


class TestHintsCannotDrift:
    def test_read_only_hint_follows_the_tier(self):
        assert read_hint_violations(served()) == []
        # … and the property can still fire: a read-tier entry carrying a writer
        # annotation is the #4474 defect.
        target = next(e for e in served() if e.risk == "read")
        rogue = dataclasses.replace(target, annotations_override=_rw())
        assert read_hint_violations([rogue]), "drift guard is vacuous"

    def test_writes_permission_follows_the_tier(self):
        assert writes_violations(served()) == []
        # `writes` is a DERIVED property, so it cannot disagree on a real entry;
        # the arm is proven against a duck-typed one, which is also the tripwire
        # if `writes` ever goes back to being a hand-set field.
        import types
        forged = types.SimpleNamespace(
            name="tortoise_probe_forged", risk=MAINTENANCE_TIER, writes=True,
            annotations=_rw())
        assert writes_violations([forged]), "drift guard is vacuous"

    def test_every_hint_is_reproduced_by_the_derivation(self):
        """No entry contributes a hand-made annotation: re-deriving from the
        entry's own tier must reproduce exactly what clients are served."""
        for e in served():
            derived = annotations_for_risk(e.risk, e.idempotent)
            assert e.annotations == derived, (
                f"{e.name}: served hints {e.annotations} are not the derivation "
                f"{derived} for risk={e.risk!r}")

    def test_replace_re_derives_the_hints(self):
        """`dataclasses.replace(risk=...)` must not keep the OLD tier's hints.

        This is the drift the tier model exists to close and the only path to it
        left in the dataclass's own API: a stored `annotations` field would be
        copied verbatim by `replace`, so a hosted/deployment variant built that
        way would serve `readOnlyHint: true` on a write tool. `annotations` is a
        property for exactly this reason.
        """
        target = next(e for e in served() if e.risk == "read")
        for tier in RISK_TIERS:
            moved = dataclasses.replace(target, risk=tier)
            assert moved.annotations == annotations_for_risk(tier, moved.idempotent), (
                f"replace(risk={tier!r}) kept stale hints {moved.annotations}")
            assert moved.writes == (tier in WRITE_RISK_TIERS)

    def test_the_three_tier_states_map_to_three_hint_states(self):
        """The table itself, so a change to it is a visible edit here too."""
        read = annotations_for_risk("read")
        maint = annotations_for_risk(MAINTENANCE_TIER)
        write = annotations_for_risk("write")
        assert (read.read_only_hint, read.destructive_hint, read.idempotent_hint) \
            == (True, False, False)
        assert (maint.read_only_hint, maint.destructive_hint, maint.idempotent_hint) \
            == (False, False, True)
        assert (write.read_only_hint, write.destructive_hint, write.idempotent_hint) \
            == (False, False, False)
        # … and a `maintenance` row may still declare itself non-idempotent, which
        # is the only way `_RISK_HINTS` can be the single statement: the measured
        # case is `tortoise_compute_confidence` (call 2 starts from call 1's write).
        assert annotations_for_risk(MAINTENANCE_TIER, False).idempotent_hint is False
        # A genuinely idempotent write keeps the retry-safety hint …
        assert annotations_for_risk("write", True).idempotent_hint is True
        # … and the destructive/admin tiers are the ones that may overwrite.
        for tier in ("destructive", "admin"):
            assert annotations_for_risk(tier).destructive_hint is True
            assert annotations_for_risk(tier).read_only_hint is False

    def test_no_registry_entry_overrides_its_derived_hints(self):
        """`annotations_override` exists ONLY so a probe can construct a
        disagreeing entry and prove the drift guards fire.

        Pinned because an override that AGREES with its tier is invisible to
        `test_every_hint_is_reproduced_by_the_derivation`, yet survives
        `dataclasses.replace(risk=...)` — bringing the stale-hint drift back
        through the one door the property design left open.
        """
        overridden = [e.name for e in served() if e.annotations_override is not None]
        assert overridden == [], overridden

    def test_the_idempotent_overrides_are_pinned_by_name(self):
        """`idempotent` is the ONE element a tier does not decide, so which
        entries override it must be a deliberate, visible act — otherwise a
        `destructive` tool could claim retry-safety by adding a keyword."""
        overrides = {(e.name, e.idempotent) for e in served()
                     if e.idempotent is not None}
        assert overrides == {
            # write tier, idempotent by operation (dedup on content/identity)
            # ⛔ `tortoise_approve_merge` is NOT here: its dedup branch falls
            # through to `_emit_event` with no already-reviewed guard, so a retry
            # appends a second DedupeRecorded/DedupeRejected (#10849 review).
            ("tortoise_checkpoint", True),
            # ⛔ `tortoise_create_document` is NOT here: the door mints a fresh
            # ulid per call and `_upsert_document` MERGEs on that id, so a retry
            # writes a second Document Source (#10849 review). It carried
            # `idempotent=True` until then — a false retry-safety claim.
            # ⛔ `tortoise_create_operator` is NOT here: it has no adoption path
            # (`_find_operator` is `ingest`-only), so a repeat writes a second
            # edge and double-counts the claim's EP weight. It carried
            # `idempotent=True` until #10849 — a false retry-safety claim that
            # clients read as `idempotentHint`.
            ("tortoise_create_point", True),
            ("tortoise_create_source", True),
            # #11609 lane C: `create_source`'s absorbing container declares the same
            # retry-safety as the door it replaces — a repeat call converges on the
            # source row identified by (url, sourceKind) rather than minting a second.
            ("tortoise_register_source", True),
            # ⛔ `tortoise_get_source_reliability` is pinned FALSE below, not omitted — it is a getter in
            # the write tier, and an earlier revision of this PR declared it
            # repeatable on "a repeat converges on the same value" — but the value
            # is CLOCK-dependent (recency-decayed prior, `now` defaults to the wall
            # clock), so a repeat past the cache interval re-stores a DIFFERENT
            # float: 0.65087406 -> 0.65087345 at +1 h -> 0.65043060 at +30 d. Same
            # property that keeps `compute_confidence` non-idempotent.
            ("tortoise_get_source_reliability", False),
            # ⛔ `tortoise_ingest` LEFT this set in #14919 (ARCHIVED), and the MEASUREMENT
            # that put it here is kept because the REPLACEMENT inherits the property: three
            # readings each looked convergent and each was falsified — its entities leg is
            # append-only for document/event, a bundle may arrive as a JSON string parsed
            # after the seam, and a bundle's points splat `props` FLAT beside `kind` (so
            # `is_operator` defeats the fold from outside `props`). The bundle's key space
            # is open-ended → no finite predicate proves it (#10849 reviews). That is why
            # `POST /v1/graphs/{graph_id}/ingest` does NOT advertise retry-safety: it
            # de-dups on the content hash, and a failure between its two write phases
            # answers `409 INGEST_PARTIAL_COMMIT` with the `batch_id` to resume from
            # (`tests/test_14919_rest_ingest.py` pins both halves). A pin here would name a
            # tool `served()` cannot resolve and assert nothing.
            # ⛔ `onboarding_demo_create` is NOT pinned here, and its absence is
            # deliberate rather than an omission: its SEED is sentinel-gated but its
            # onboarding RECEIPT CAS-writes on every call (#10849 review), so it was
            # pinned False — until #4282 Phase 3.2 REMOVED the tool from the registry
            # altogether. It is now in neither `TOOL_REGISTRY` nor
            # `RETIRED_TOOL_REGISTRY`, and deliberately NOT in
            # `RETIRED_USE_INSTEAD` either (that map REDIRECTS a caller to a
            # replacement name; the owner's 2026-09-22 ruling DROPPED this container
            # rather than rehoming it, so there is no name to redirect to — the
            # hosted route is `POST /v1/demo` in `hosted_api.py`). A pin naming a
            # tool `served()` cannot resolve would assert nothing and red this set.
            # ⛔ `tortoise_mitigate_operator` is pinned FALSE below, not omitted — its own description
            # says a re-assertion after withdrawal MINTS A NEW mitigation Point,
            # so convergence is conditional on the mitigation's current STATE —
            # which no argument predicate can see (#10849 review).
            ("tortoise_mitigate_operator", False),
            # maintenance tier, NOT idempotent: a repeat call re-stores a
            # re-derived score (#4122 measurement: 0.693315 -> 0.693320)
            ("tortoise_compute_confidence", False),
            ("tortoise_get_confidence", False),
            # #11609 P2: the container now ABSORBS both non-idempotent doors above —
            # `recompute=True` is `tortoise_compute_confidence` and the `claim_id` arm is
            # `tortoise_get_confidence` — so an advertisement that derives
            # `idempotentHint=True` from its `maintenance` tier would tell a retrying
            # client that a call which re-derives and re-stores a score is safe to
            # repeat. Pinned BY NAME here for the same reason those two are: the arms
            # carry the operation, so the declaration must travel with them.
            ("tortoise_check_confidence", False),
        }, sorted(overrides)

    def test_write_names_are_exactly_the_writing_tiers(self):
        """`WRITE_TOOL_NAMES` (the permission set AND the read-velocity
        classification set) is the tier derivation, over the served set."""
        from tortoise.mcp_server import WRITE_TOOL_NAMES

        expected = frozenset(e.name for e in served() if e.risk in WRITE_RISK_TIERS)
        # NOTE: `WRITE_TOOL_NAMES` IS `get_write_tool_names()` and `expected` is the
        # same comprehension, so this chain is one assertion said three ways — it
        # catches a broken derivation, never an independent disagreement. The
        # INDEPENDENT pins are the literal count below, the gate's own refusals
        # (`tests/test_tool_registry.py::test_gate_refuses_read_scope_…`, which
        # calls `_enforce_mcp_tool_scope` per name) and the served-vs-registry
        # comparison in `TestTheReadThroughToolsRegressionPin`.
        assert get_write_tool_names() == expected == WRITE_TOOL_NAMES
        # 48 -> 45: #4282 Phase 3.2 removed three writing tools from the served
        # registry (`tortoise_onboarding_github_connect` (admin),
        # `tortoise_onboarding_seed` and `tortoise_onboarding_demo_create`).
        # 45 -> 43: #11609 batch 1 removed two more writing tools, both ARCHIVED rather
        # than retired-forward (`tortoise_backfill_v25` (destructive) and
        # `tortoise_pack_install` (admin)).

        # 43 -> 49: #11609 Phase 2 +6 — the six containers are all writing-tier, and the
        # fourteen doors they absorb are NOT subtracted because a retired door stays
        # SERVED and keeps its tier: destructive 24 -> 28 (+4: `update_knowledge`,
        # `supersede_knowledge`, `adjust_relationship`, `refresh_confidence`), write
        # 15 -> 17 (+2: `write_question`, `record_decision`), admin unchanged at 4.
        # 28 + 17 + 4 = 49, which is the measured `len(expected)` at that head.
        # 49 -> 54 for lane C: its six containers are ONE read (`check_connection`) and
        # FIVE writing — `register_source` (write), `manage_source_trust`,
        # `index_sources_from_directory`, `mine_knowledge_from_session`,
        # `mine_knowledge_from_directory` (destructive) — and the seven doors it retires are
        # NOT subtracted, because a retired door stays SERVED and keeps its tier. Measured:
        # destructive 28 -> 32, write 17 -> 18, admin 4. 32 + 18 + 4 = 54.
        # 54 -> 56 (#11609 lane P7): `tortoise_link_entities` (write) and
        # `tortoise_delete_knowledge` (destructive, the kept entry under the target
        # spelling, beside the retired `tortoise_delete` shim). `tortoise_poll_events`
        # replaces `tortoise_events_poll` one-for-one and `get_historical_knowledge` is a
        # read, so neither moves this census.
        # 56 -> 55 (#11609 lane P12): `tortoise_org_create` (`admin`, writing half) was
        # ARCHIVED — an archived door is not a shim, so it leaves the served census rather
        # than moving between halves. `tortoise_query`, archived in the same lane, was
        # `read`, so it left the READING half (see `test_every_tier_is_enumerated`) and is
        # absent from this census — this number is unchanged by it, and saying so is the
        # point: an archive removes a row from exactly one half.
        # ⛔ #14919: 55 -> 54 — `tortoise_ingest` (`write`) ARCHIVED. Stated separately from
        # the pin above because these are two different populations (this one is the
        # WRITING half of `served()`, that one is read+maintenance); the archive is the
        # only event that moves both, and only ever by one.
        assert len(expected) == 54, sorted(expected)  # census, hard-coded


class TestTheMitigationWriteIsNeverAdvertisedAsRepeatable:
    """#10895 review — a write's HINT and its DESCRIPTION are two halves of one
    served surface, and on this operation they disagreed.

    `tortoise_mitigate_operator` is `idempotent=False` because its own description
    says a re-assertion after withdrawal mints a NEW mitigation Point: convergence
    is conditional on the mitigation's current STATE, which no argument predicate
    can see. `tortoise_operator_action(action="mitigate")` dispatches to THE SAME
    writer, yet its description still promised "creates/updates the mitigation
    Point (idempotent)".

    So a caller refused by the retry boundary read `retry_safe: false` in the
    payload and "(idempotent)" in the very tool it had just called — `committed`
    unknown, and the served prose telling it a retry converges. The hint was
    already conservative; the description is the channel an LLM actually uses to
    choose and re-issue a call, so the condition has to be stated there too.

    Enforced by ENUMERATION over the handlers rather than by naming the two
    entries: a future tool that reaches the same writer inherits the requirement
    instead of reintroducing the defect one field over.
    """

    @staticmethod
    def mitigation_writers() -> list[ToolDefinition]:
        """Every served entry whose handler reaches `sdk.mitigate_operator`.

        Read from the CODE, not from a list: `sdk_method` covers the direct
        binding, and a handler-served entry (`tortoise_operator_action`) is found
        by its source calling the same writer — the two are the same write.
        """
        import inspect

        from tortoise import mcp_server

        found: list[ToolDefinition] = []
        for entry in served():
            if entry.sdk_method == "mitigate_operator":
                found.append(entry)
                continue
            handler = getattr(mcp_server, entry.name, None)
            if handler is None:
                continue
            try:
                source = inspect.getsource(handler)
            except (OSError, TypeError):  # pragma: no cover — dynamic handlers
                continue
            if "mitigate_operator" in source:
                found.append(entry)
        return found

    def test_the_enumeration_finds_every_door_to_the_same_writer(self):
        """Pinned by name so the enumeration cannot silently collapse to empty
        and make the property below vacuously true.

        Renamed from `…both_doors…` by #11609 Phase 2: the ENUMERATION found a
        THIRD door when the container shipped, which is the enumeration working as
        designed — `tortoise_adjust_relationship`'s handler reaches
        `mitigate_operator` on its reason=/strength=/credibility= arm. Pinning the
        new door here is what keeps the property below covering it.
        """
        assert {e.name for e in self.mitigation_writers()} == {
            "tortoise_mitigate_operator",   # the direct binding
            "tortoise_operator_action",     # handler-served, same writer
            "tortoise_adjust_relationship",  # handler-served, same writer (#11609 P2)
        }

    def test_no_door_to_the_mitigation_write_claims_unqualified_idempotence(self):
        """The condition, not just the hint. A bare "(idempotent)" is the false
        claim; the withdrawal caveat is what makes the sentence true."""
        offenders = [
            (e.name, e.description)
            for e in self.mitigation_writers()
            if "(idempotent)" in e.description or "withdraw" not in e.description
        ]
        assert offenders == [], (
            "a tool that reaches `mitigate_operator` advertises the write as "
            "unconditionally repeatable, or omits the withdrawal condition: "
            f"{offenders}"
        )

    # `test_the_sdk_door_states_the_same_condition` was deleted WITH its door: #4282
    # deleted `TortoiseSDK.operator_action`, so the SDK docstring that test read no
    # longer exists. ⛔ Coverage is NOT equivalent, and saying so is the point —
    # `test_no_door_to_the_mitigation_write_claims_unqualified_idempotence` above
    # grades the MCP tool DESCRIPTIONS only (`mitigation_writers()` enumerates registry
    # entries, never SDK methods). The SDK surface for this same write SURVIVES as
    # `TortoiseSDK.mitigate_operator`, and NOTHING reads its docstring — so re-adding
    # "(idempotent)" there would ship with every gate green, which is the exact defect
    # the deleted test existed to catch, one door over. Re-pin that docstring if the
    # SDK channel becomes load-bearing.


class TestTheReadThroughToolsRegressionPin:
    """The bug itself: a `graphs:read` key could call a tool whose handler writes,
    *and* the tool advertised `readOnlyHint: true` (which clients auto-approve
    on). The permission stays; the false hint goes."""

    def test_they_keep_read_scope(self):
        from tortoise.mcp_auth import _current_legacy_full_access, _current_scopes
        from tortoise.mcp_server import _enforce_mcp_tool_scope

        scopes_tok = _current_scopes.set(["graphs:read"])
        legacy_tok = _current_legacy_full_access.set(False)
        try:
            for name in MAINTENANCE_TOOLS:
                _enforce_mcp_tool_scope(name)  # must NOT raise
        finally:
            _current_scopes.reset(scopes_tok)
            _current_legacy_full_access.reset(legacy_tok)

    def test_they_do_not_claim_to_be_read_only(self):
        entries = {e.name: e for e in served()}
        for name in MAINTENANCE_TOOLS:
            entry = entries[name]
            assert entry.risk == MAINTENANCE_TIER, name
            assert entry.annotations.read_only_hint is False, (
                f"{name}: readOnlyHint must be false — clients auto-approve on it "
                f"and this tool refreshes stored state (#4122)")
            # and it is NOT a write, so it never needs graphs:write
            assert entry.writes is False, name
        # idempotent by default — except the two that re-store a re-derived score on
        # a repeat call (both take the same lazy `dream(dirty_only=True)` path).
        for name in ("tortoise_get_confidence", "tortoise_compute_confidence"):
            assert entries[name].annotations.idempotent_hint is False, name

    def test_the_hint_the_client_sees_is_the_false_one(self):
        """The regression is about the SERVED hint, not the registry value — read
        it back off the registered tool, as a client would — and check ALL THREE
        hints for EVERY served tool, not just the trio's `readOnlyHint`."""
        import asyncio

        from tortoise.mcp_server import mcp

        async def _tools():
            return {t.name: t for t in await mcp._list_tools()}

        tools = asyncio.run(_tools())
        assert tools, "served tool list is empty — the check would be vacuous"
        # #11609 Phase 2 retired `tortoise_get_confidence` FORWARD (#3883), so it is
        # deliberately off the advertised list and a client never sees its hint —
        # the loop below can only pin what is advertised. The skip is asserted, not
        # assumed: every MAINTENANCE_TOOLS name that is absent from the list must be
        # a RETIRED_TOOL_REGISTRY entry.
        retired_names = {e.name for e in RETIRED_TOOL_REGISTRY}
        off_list = [n for n in MAINTENANCE_TOOLS if n not in tools]
        assert all(n in retired_names for n in off_list), (
            f"maintenance tools missing from the served list without a retirement "
            f"record: {sorted(set(off_list) - retired_names)}")
        for name in (n for n in MAINTENANCE_TOOLS if n in tools):
            ann = tools[name].annotations
            assert ann is not None, f"{name}: no annotations on the served tool"
            assert ann.read_only_hint is False, (
                f"{name}: served readOnlyHint is {ann.read_only_hint!r} — clients "
                f"auto-approve on it and this tool refreshes stored state (#4122)")
        # The served surface must equal the derivation for every advertised tool.
        by_name = {e.name: e for e in served()}
        mismatches = []
        for name, tool in tools.items():
            entry = by_name.get(name)
            if entry is None:
                mismatches.append(f"{name}: served but absent from the registry")
                continue
            ann = tool.annotations
            for attr, expected in (
                # ⛔ The v2 field names. `readOnlyHint`/`destructiveHint`/
                # `idempotentHint` only resolve once `fastmcp` has been imported
                # (its `_compat` module installs warn-once camelCase property
                # shims, documented as a temporary bridge), and `getattr(…, None)`
                # would read an absent attribute as "disagrees with the tier" — the
                # same silent-default shape that made `tools/bridge_table.py` claim
                # every tool was not read-only on the fastmcp 4 bump (#15311).
                ("read_only_hint", entry.annotations.read_only_hint),
                ("destructive_hint", entry.annotations.destructive_hint),
                ("idempotent_hint", entry.annotations.idempotent_hint),
            ):
                served_value = getattr(ann, attr, None)
                if served_value is not expected:
                    mismatches.append(
                        f"{name}: served {attr}={served_value!r}, tier says {expected!r}")
        assert mismatches == [], mismatches


#: The family whose bare repeat call RE-APPLIES values over a node that already
#: exists: `create_subject` / `create_object` / `create_entity` write the caller's
#: props ON MATCH (#9572 fixed the FABRICATED discriminator default — a caller who
#: names no kind now journals none, and the fold supplies `"other"` ON CREATE only
#: — so the props lane is what the tier rests on now), and `mine_conversations`
#: wraps the corpus re-ingest (`ingest_corpus`, `destructive` for that reason).
#:
#: All four served `destructiveHint: true` on `main` (`_rw()`), so tiering them
#: `write` silently removed the client's confirmation at the moment the call got
#: MORE dangerous (#4122 review, MEDIUM). They keep `graphs:write` either way — the
#: tier only decides the hint — so this is not a permission change.
IDENTITY_UPSERT_OVERWRITERS = (
    "tortoise_create_subject",
    "tortoise_create_object",
    "tortoise_create_entity",
    # ⛔ #11609 lane C RETIRED `tortoise_mine_conversations` into the mining
    # containers, so the name is no longer in `_list_tools()` and cannot carry a
    # client-facing hint assertion. The absorbing door that performs the same
    # re-ingest-then-mine write is the live one, and it is the entry a client now
    # sees, so it is what the hint must hold true for.
    "tortoise_mine_knowledge_from_session",
)

#: The ADVERTISED subset of the family, for the assertions read back off the SERVED
#: `tools/list`. `_list_tools()` cannot answer for a retired-forward name — it is not
#: in the listing — so a client-facing hint assertion must name the entry a client
#: actually receives. #11609 door-retirement wave retired `tortoise_create_subject` /
#: `tortoise_create_object` FORWARD into `tortoise_create_entity` (the same write path,
#: same `destructive` tier), which is exactly the replacement lane C recorded when it
#: retired `tortoise_mine_conversations` into its mining container. The two retired
#: aliases keep their tier/hint/permission assertions in the tuple above: they are
#: still SERVED (#3883), and "is the tier right" and "what does the listing say" are
#: different questions that this file asks separately.
IDENTITY_UPSERT_OVERWRITERS_LISTED = (
    "tortoise_create_entity",
    "tortoise_mine_knowledge_from_session",
)


class TestTheIdentityUpsertFamilyKeepsItsConfirmation:
    """A repeat call applies values over an existing node, so these may not claim
    to be additive (#9572 is the bug fix, this is the HINT).

    Both halves fail on the pre-fix code: there the four are `risk="write"`, so
    `destructiveHint` is `False`.
    """

    def test_the_tier_is_destructive_and_the_permission_is_untouched(self):
        entries = {e.name: e for e in served()}
        for name in IDENTITY_UPSERT_OVERWRITERS:
            entry = entries[name]
            assert entry.risk == "destructive", (
                f"{name}: re-applying props over an existing node is "
                f"`destructive`, not additive (#4122 axis)")
            assert entry.annotations.destructive_hint is True, (
                f"{name}: destructiveHint must stay true — `main` served it true "
                f"and a bare repeat call re-applies caller props ON MATCH")
            assert entry.annotations.read_only_hint is False, name
            # write and destructive BOTH derive `writes`, so nothing about key
            # scope moves: a `graphs:read` key was refused before and is refused now.
            assert entry.writes is True, name

    def test_the_served_hint_is_the_destructive_one(self):
        """Read it back off the registered tool, as a client would — the registry
        value agreeing with itself is not the property that matters."""
        import asyncio

        from tortoise.mcp_server import mcp

        async def _tools():
            return {t.name: t for t in await mcp._list_tools()}

        tools = asyncio.run(_tools())
        assert tools, "served tool list is empty — the check would be vacuous"
        for name in IDENTITY_UPSERT_OVERWRITERS_LISTED:
            ann = tools[name].annotations
            assert ann is not None, f"{name}: no annotations on the served tool"
            assert ann.destructive_hint is True, (
                f"{name}: served destructiveHint is {ann.destructive_hint!r} — a "
                f"client gates its confirmation on this and a bare repeat call "
                f"re-applies caller props ON MATCH (#4122 axis)")
            assert ann.read_only_hint is False, name


class TestReadTierCannotHideAnOutOfBoundaryWrite:
    """`events_poll` purges expired `:GraphEvent` rows from `event_store.py`, i.e.
    outside `sdk.py`, so `sdk_graph_mutators()` cannot see it. The carve-out is
    declared (`RETENTION_CARVEOUTS`) and this arm is what makes the declaration
    load-bearing: an undeclared read/maintenance tool that reaches one of those
    operations fails."""

    def test_the_declared_carveout_is_the_only_one(self):
        import tool_surface_capabilities as tsc

        declared = set(tsc.RETENTION_CARVEOUTS)
        # #11609 lane P7: the LIVE door is the approved target spelling, and its RETIRED
        # declaration is served too (#3883) — one carve-out per SERVED name.
        assert declared == {"tortoise_poll_events", "tortoise_events_poll"}, sorted(declared)
        assert tsc.write_classification_violations(tsc.served_registry()) == []

    def test_an_undeclared_read_tool_reaching_one_fails(self, monkeypatch):
        import tool_surface_capabilities as tsc

        # Pretend the accessor the paged read reaches were an out-of-boundary
        # mutator: it is NOT declared, so the arm must fire for it. #10602 moved
        # that read off `sdk.query` (no LIMIT in its Cypher) onto
        # `paginated_query`, which is the accessor its handler actually reaches now
        # — probing `query` tests a binding that no longer exists and passes
        # vacuously. This is the third copy of the probe (two live in
        # test_tool_registry.py); the key must move in ALL of them.
        # ⛔ #11609 lane P12: the row that reaches `_paginated_query` is now the SERVED
        # alias `tortoise_paginated_query` — the door that used to hold the binding is
        # archived — so the assertion names THAT tool.
        # ⛔ #12901 FINAL batch: `paginated_query` was PRIVATISED to
        # `_paginated_query`, and the registry row this arm keys on
        # (`tortoise_query.sdk_method`) was re-pointed with it — so the probe's key
        # moves too. Keying the public spelling now matches no row at all, which
        # makes the arm pass vacuously (measured: `violations == []`).
        monkeypatch.setitem(
            tsc.OUT_OF_BOUNDARY_MUTATORS, "_paginated_query",
            "probe: pretend a mutation lives outside sdk.py")
        violations = tsc.write_classification_violations(tsc.served_registry())
        assert any("out-of-boundary mutation" in v and "tortoise_paginated_query" in v
                   for v in violations), violations
        # …and a `maintenance` or writing tool is not what this arm is for.
        assert not any("out-of-boundary mutation" in v
                       and "tortoise_create_point" in v for v in violations)


class TestPureReadsStillOnlyNeedReadScope:
    def test_every_read_tier_tool_is_admitted_with_graphs_read(self):
        from tortoise.mcp_auth import _current_legacy_full_access, _current_scopes
        from tortoise.mcp_server import _enforce_mcp_tool_scope

        reads = [e.name for e in served() if e.risk == "read"]
        assert reads, "no read-tier tool — the check would be vacuous"
        scopes_tok = _current_scopes.set(["graphs:read"])
        legacy_tok = _current_legacy_full_access.set(False)
        try:
            for name in reads:
                _enforce_mcp_tool_scope(name)  # must NOT raise
        finally:
            _current_scopes.reset(scopes_tok)
            _current_legacy_full_access.reset(legacy_tok)

    def test_a_read_tier_entry_carries_the_read_hint(self):
        read = next(e for e in served() if e.risk == "read")
        assert read.annotations.read_only_hint is True
        assert read.writes is False
        # sanity: the two shorthands still describe the two pre-existing states
        assert _ro().read_only_hint is True and _rw().read_only_hint is False


class TestThisGuardSuiteIsActuallySelected:
    """A drift guard that no CI leg SELECTS protects nothing — and it is worse
    than absent, because this module's docstring and the `OVERRIDES:` note in
    `docs/product/canonical-mcp-tools.md` cite it as *the* enforcement of the tier
    axis (#4122 review).

    `tools/ci_selection.py::integrity()` — the required `manifest-integrity` job —
    rglobs `tests/**/test_*.py` and reds on every file `classify_test_file()`
    cannot place in a surface; `select()` then builds EVERY leg FROM the manifest,
    so the same omission also means the file runs nowhere. This pins the three
    rows that make it both classified and selected, here in the file they
    protect, so a later manifest edit that drops one reds at the guard it would
    have disarmed — not only in a gate a lane can mistake for bookkeeping.
    """

    MANIFEST = Path(__file__).resolve().parents[1] / "config" / "ci-surfaces.yml"
    THIS = "test_tool_risk_tiers.py"

    def _manifest(self) -> dict:
        import yaml

        manifest = yaml.safe_load(self.MANIFEST.read_text())
        assert isinstance(manifest, dict), f"{self.MANIFEST} did not parse to a mapping"
        return manifest

    def test_a_surface_classifies_it(self):
        from tools.ci_selection import classify_test_file

        surface = classify_test_file(self.THIS, self._manifest())
        assert surface is not None, (
            f"{self.THIS} is registered in NO CI surface — `--integrity` reds the "
            f"required `manifest-integrity` job and no leg ever selects this file"
        )
        # `tortoise/tool_registry.py` is a SHARED_MODULE that expands to the full
        # matrix, so any surface runs these pins on the diff that matters; `core`
        # is where the sibling `test_tool_registry.py` lives, and `core` is the
        # selector's own fallback for an unmapped tests/ path.
        assert surface == "core"

    def test_tier1_also_carries_it_so_a_docs_only_pr_grades_it(self):
        # `docs/product/bridge-table.md` and `mcp-rename-table.md` are the visible
        # face of these pins (both regenerated by their own generators), so the
        # PR shape most likely to leave them stale must still run this file.
        assert self.THIS in set(self._manifest().get("tier1") or ()), (
            "without the `tier1` row a docs-only PR never grades the tier/hint "
            "pins, and the regenerated tables are exactly what such a PR edits"
        )

    def test_it_carries_a_durations_weight(self):
        durations = self._manifest().get("durations") or {}
        assert self.THIS in durations, (
            "an absent weight packs at the flat DEFAULT_FAST_WEIGHT, so the push "
            "split is duration-blind for this file (#3400)"
        )
        assert isinstance(durations[self.THIS], (int, float))

    def test_the_durations_weight_is_the_flat_default_until_a_sweep_measures_it(self):
        """#4122 review (LOW): a file ADDED BY A PR carries the FLAT default.

        The row shipped with a local dev-box reading (8.7 s) and a note that did NOT
        LEAD with `# unmeasured`. Both halves were wrong against this manifest's own
        rule: the header says a weight is a SHARD-LAYOUT input, so a dev-box number
        must not decide which files share a shard (the #2818/#3419 convention, pinned
        by name for `test_pack_value_declarations_2818.py`), and a note that does not
        LEAD with the marker is PRESERVED verbatim by
        `tools/ci_timing.py::render_refreshed_manifest` — so after merge the row would
        keep asserting "ADDED BY THIS PR … no CI sample exists yet" indefinitely, the
        stale-provenance rot the header's own rule exists to prevent.

        Two arms, because the marker alone cannot tell a CI measurement from a
        hand-set local reading:

        * the row LEADS with `# unmeasured` → it is in the unmeasured state, so its
          weight must be the flat `DEFAULT_FAST_WEIGHT`;
        * it does not → it claims to be a MEASUREMENT, so it may not also claim "no CI
          sample exists yet" or cite a LOCAL reading. That contradiction is exactly
          the pre-fix row (8.7 s, no marker, "ADDED BY THIS PR … no CI junit sample
          exists yet"), and it is the only shape a pin can red without failing
          forever on a legitimate post-merge measurement (the refresh CLEARS a
          marker-leading tail and rewrites the value, so a measured row passes both
          arms).
        """
        from tools.ci_selection import DEFAULT_FAST_WEIGHT

        weight = self._manifest()["durations"][self.THIS]
        tail = self._row_tail()
        assert self._LEADS_WITH_UNMEASURED.match(tail) or weight > 0, (
            f"{self.THIS} carries a non-positive weight {weight}s — a sweep has "
            f"collected the file, so its value must be a real measurement")
        if self._LEADS_WITH_UNMEASURED.match(tail):
            assert weight == DEFAULT_FAST_WEIGHT, (
                f"{self.THIS} is marked unmeasured but carries {weight}s — an "
                f"unmeasured row carries the flat {DEFAULT_FAST_WEIGHT}s default; a "
                f"local timing is not an input to the shard layout (#3400/#4348)"
            )
            return
        for claim in ("NO CI", "no CI", "ADDED BY THIS PR", "LOCAL reading",
                      "local reading", "dev-box"):
            assert claim not in tail, (
                f"{self.THIS} carries no leading `# unmeasured` marker, so its row "
                f"claims to be a MEASUREMENT — but its note still says {claim!r}. "
                f"That note is preserved VERBATIM by `render_refreshed_manifest`, "
                f"so it would assert a false provenance forever (#4122 review: the "
                f"row must LEAD with `# unmeasured` while no sweep has collected it, "
                f"with any local reading kept as provenance for the flat default)"
            )

    #: `tools/ci_timing.py::render_refreshed_manifest` clears the marker by its
    #: LEADING TOKEN, so this pin reads it the same way rather than by substring.
    _LEADS_WITH_UNMEASURED = re.compile(r"[ \t]*#\s*unmeasured\b")
    _DURATIONS_ROW = re.compile(r"\s{2}(?P<key>[^\s:#]+):\s*[\d.]+\s*(?P<tail>#.*)?$")

    def _row_tail(self) -> str:
        """The `durations:` row's trailing comment, or "" when the row has none."""
        for line in self.MANIFEST.read_text(encoding="utf-8").splitlines():
            m = self._DURATIONS_ROW.match(line)
            if m is not None and m.group("key") == self.THIS:
                return m.group("tail") or ""
        return ""
