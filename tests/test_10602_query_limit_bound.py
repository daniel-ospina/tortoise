"""#10602 — the bound that outlived the door it was found on.

⛔ **WHAT HAPPENED TO THIS FILE.** It used to hold fifteen cases, twelve of which drove
`mcp_server.tortoise_query` — its `limit` on the plain structural path, the `offset=`/
`page=` arm, the served description, the reserved-filter-key refusal, the paged shape.
#11609 lane P12 **ARCHIVED** that door (owner ruling 2026-11-12: everything outside the
approved 27 is removed, not forwarded). ⛔ None of the four spellings became
inexpressible: the MCP handler DECLARES `entity_type` (and none of `text=`, `page=`,
`filters=`), while the SDK method declares `entity_type` AND the property-filter
passthrough, so `text=` and `page=` were applied as property filters that match nothing
and a non-Point `entity_type` served the Points population. All four refusals were CARRIED
into `tortoise_search_knowledge` in the same change (pinned by
`TestTheArchivedDoorsDroppedArgsAreRefusedAtTheDestination`) rather than dying with the
spelling. The twelve door-bound cases test a surface that no longer exists as written,
which is why they moved to the destination pin.

The door-bound half of this invariant did NOT disappear with them. It is pinned at the
destination by `tests/test_11609_p12_query_destination.py`:

  · `TestTheExactReadIsBounded::test_the_exact_read_reaches_the_limited_accessor` — the
    #10602 defect itself: `mode="full_text"` must reach `_paginated_query` (which applies
    a `LIMIT`) and must NOT reach `_query` (which has none in its Cypher — the -32009
    shape at the transport bound);
  · `TestANonStringKindIsRefused` — the #12582 guard, moved into the container in the same
    batch;
  · `TestThePointersAndAliasesResolve` — the pointer/alias proofs, including the paging
    arguments `tortoise_paginated_query` advertises.

**This file keeps the three subjects that were never about the door.** They read FILES —
a census doc, the served skills, the retirement map — so no archive can invalidate them
structurally, and each was caught as a real finding by a review round on #10602/#11057.
Deleting them with the twelve would have been the false-green shape: a suite that looks
leaner because a review found it inconvenient.

Run with (no database):
  TORTOISE_TEST_CARVE_OUT=1 python -m pytest tests/test_10602_query_limit_bound.py -q
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def test_the_tag_arms_unbounded_read_and_non_total_order_are_censused():
    """Review round 4 (P2-2, second half) — the residue this PR cannot fix is RECORDED.

    The bound reached the structural arm's accessor. It could not reach the `tag=` arm's:
    `query_points_by_tag` accepts no `skip`/`limit`, so the handler reads the whole tagged
    population and slices it — the bound is on the RESPONSE, not the READ. Bounding that
    accessor is a public SDK signature change and needs the owner's approval (`AGENTS.md`
    → *MCP/SDK Surface Approval*), so the contract's census is where a lane auditing #8447
    must be able to find it. Two facts have to survive: the READ is unbounded, and the
    order the page walk depends on is not total (#5346's defect, on an accessor that suite
    does not pin).

    ⛔ #11609 lane P12 ARCHIVED the MCP door, and that does NOT retire the row: the
    container arm the door's pointers now name (`tortoise_search_knowledge(mode="tag")`)
    slices the same accessor the same way, so the residue is live. The row states the
    archive in its own subject cell — this assertion reads the row, so a lane that deletes
    the row believing the door took the defect with it reds here.

    Non-vacuous: the census carried no `tag=` row at all before this pin, so it reds on the
    pre-fix doc rather than passing over a row it never checked.
    """
    from pathlib import Path

    doc = (Path(__file__).resolve().parent.parent / "docs" / "architecture"
           / "BOUNDED-OPERATION-CONTRACT.md").read_text(encoding="utf-8")
    rows = [ln for ln in doc.splitlines()
            if ln.startswith("| `tortoise_query(tag=…)`")]
    assert len(rows) == 1, (
        f"expected exactly ONE `tortoise_query(tag=…)` census row, found "
        f"{len(rows)} — the arm whose READ the bound never reached is not "
        "recorded, so a lane reads the tool as fixed")
    row = rows[0]
    # The READ/response distinction is the whole point of the row.
    assert "query_points_by_tag" in row, f"the row names no accessor: {row}"
    assert "**no** bound on the READ" in row, (
        f"the row does not say the read is unbounded — a lane would re-derive "
        f"the handler-side slice as a fix: {row}")
    # …and the walk it advertises is only lossless on a TOTAL order.
    assert "id(n)" in row and "#5346" in row, (
        f"the row does not record the non-total order the page walk depends "
        f"on: {row}")
    # The residue has a home, not just a complaint.
    assert "#11062" in row, f"the row cites no follow-up: {row}"
    # …and the row must not read as a live MCP door's census at a head where it is not.
    assert "ARCHIVED" in row, (
        "the row still reads as the census of a live MCP door — #11609 lane P12 "
        "archived `tortoise_query`, and a census that does not say so is the "
        f"reader-trusts-a-stale-row failure: {row}")


#: The spellings a BOUNDED STRUCTURAL READ of one kind's population can be issued in at this
#: head, and the population this arm walks them by. `tortoise_query(kind…` is the ARCHIVED
#: door's spelling, which an upstream-pinned mirror still instructs until the author repo is
#: fixed and re-cut (`--sync`); `tortoise_search_knowledge(mode="full_text"` is the live
#: container arm the archived door's own retired pointers name, and the spelling the skills
#: authored in THIS repo were re-pointed to in #11609 lane P12. Keyed on a TUPLE because the
#: property is "issues a bounded population read", not "names one door": a literal here is
#: an arm that stops examining anything the day the spelling moves, and its own first
#: assertion ("the walk found SOMETHING") is what catches that — it did, in that lane.
_BOUNDED_STRUCTURAL_READS = (
    "tortoise_query(kind",
    'tortoise_search_knowledge(mode="full_text"',
    "tortoise_search(",
)


def test_every_editable_served_skill_that_reads_a_population_discloses_the_bound():
    """Review round 5 (findings P2-1 / F2) — the SHIPPED consumers, not only the tool text.

    #10602's cost does not land on the tool call, it lands on the skill an agent loaded: a
    skill that presents a bounded structural read as a complete enumeration makes its
    reader report a subset as the whole set.

    SCOPE IS "WHAT THIS TREE MAY EDIT". `config/served-skills-upstream.yml` pins three
    skills as DERIVED mirrors of the MIT skills repo; editing one in place is exactly the
    defect review round 5 reverted (P1-1), because the fix belongs upstream and must come
    back through `--sync`. So a pinned skill is out of scope HERE by construction.

    Value whose presence makes this fail: an in-scope skill that issues a
    `tortoise_query(kind…` read without the two things that make the bound usable — the walk
    (`offset=`) and the signal it terminates on (`hasMore`).

    ⛔ #11609 lane P12 archived the door those skills name. That makes this row MORE
    load-bearing, not less: the skills are served readers that still instruct a retired
    spelling, and they are upstream-pinned, so the disclosure they owe their reader is the
    half this tree can still hold them to. When the upstream fix lands (`--sync` + the
    pointer moved to `tortoise_search_knowledge(mode="full_text")`), this row's `checked`
    population is expected to change — the assertion is that the walk found SOMETHING,
    never that it found the same skills.

    ⛔ AND IT DID CHANGE, WHICH IS WHY THE SPELLINGS ARE A TUPLE AND NOT A LITERAL: the two
    skills authored HERE were re-pointed to the destination in that same lane, so a walker
    keyed on `tortoise_query(kind` found NOTHING and the arm failed for proving nothing
    (its own first assertion caught it, exactly as designed). The property is about a
    BOUNDED STRUCTURAL READ, not about one door's name, so both spellings are walked:
    `tortoise_query(kind…` (what an upstream-pinned mirror still says) and
    `tortoise_search_knowledge(mode="full_text"` (what a caller can actually issue now).
    """
    from pathlib import Path

    from tools import served_skills_parity as sp

    repo = Path(__file__).resolve().parents[1]
    served_root = repo / "website/apps/dashboard/public/skills"
    manifest = sp.load_manifest(repo / sp.MANIFEST_REL)
    pinned = {
        Path(entry["served_path"]).parent.name
        for entry in manifest["skills"].values()
    }

    checked, offenders = [], []
    for skill in sorted(served_root.iterdir()):
        doc = skill / "SKILL.md"
        if not doc.is_file():
            continue
        text = doc.read_text(encoding="utf-8")
        if not any(spelling in text for spelling in _BOUNDED_STRUCTURAL_READS):
            continue  # does not issue a structural read — nothing to disclose
        checked.append(skill.name)
        if "hasMore" not in text or "offset" not in text:
            offenders.append(skill.name)

    assert pinned <= {skill.name for skill in served_root.iterdir() if (skill / "SKILL.md").is_file()}, (
        "a pinned served skill is missing from the served tree")
    assert checked, (
        "no served skill was examined — the walk found nothing, so this arm proves "
        "nothing (a rename of the served-skills directory would do it)")
    assert offenders == [], (
        "a served skill reads a bounded population but does not tell its reader so "
        f"(#10602 review P2-1): {offenders}. State the cap AND the walk — `offset=` "
        "plus `hasMore` — or the skill reports a subset as a complete set.")


@pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 retired pointer map")
def test_the_retirement_pointer_names_the_walk_it_recommends():
    """#11057 review F3 — the string a retired-tool caller is actually told to follow.

    `RETIRED_USE_INSTEAD` is SERVED, not cosmetic: `tortoise/mcp_server.py` renders it into
    the retired shim's message and description, and `docs/product/mcp-rename-table.md` is
    GENERATED from it. The pointer used to read `tortoise_query(tag=...)`, which after
    #10602 capped its RESPONSE at the un-paginated default and answered a plain list with no
    `hasMore`/`total` — so following the printed migration landed on a truncated answer
    indistinguishable from a complete one.

    ⛔ #11609 lane P12 re-pointed it at `tortoise_search_knowledge(mode="tag", …)`, which is
    a CONTAINER, so the requirement is unchanged and now also load-bearing for the archive:
    a caller who follows the hint must land somewhere that can be walked and that says when
    it stopped. `tests/test_11609_p12_query_destination.py` drives that arm; this row reads
    the STRING the caller is actually shown.

    Non-vacuous on the pre-fix map: the value named neither `offset=` nor `limit=`, and the
    generated table's two rows carried the bare form.
    """
    from pathlib import Path

    from tortoise.tool_registry import RETIRED_USE_INSTEAD

    expr = RETIRED_USE_INSTEAD["tortoise_query_points_by_tag"]
    assert "offset=" in expr and "limit=" in expr, (
        "the retirement pointer still names the bare read, so a caller who follows it "
        f"lands on a truncated response that cannot be walked: {expr!r}")
    assert "mode=" in expr, (
        "the pointer names a container without the discriminator that selects the tag arm "
        f"— the container's DEFAULT is the ranked hybrid read, another operation entirely: "
        f"{expr!r}")

    doc = (Path(__file__).resolve().parent.parent / "docs" / "product"
           / "mcp-rename-table.md").read_text(encoding="utf-8")
    # Matched by NAME, never by the migration table's row NUMBER: that index is GENERATED
    # (the retired list's position), so hard-coding it reds on any change to the retired set
    # instead of on a change to the pointer.
    named = [ln for ln in doc.splitlines()
             if "tortoise_query_points_by_tag" in ln and "search_knowledge" in ln]
    assert named, (
        "the generated rename table has no row carrying the retirement pointer this map "
        "serves — regenerate it (`python tools/mcp_rename_table.py`) in the same change")
    assert any("offset=" in ln for ln in named), (
        f"the generated rename table's row lost the walk: {named}")
