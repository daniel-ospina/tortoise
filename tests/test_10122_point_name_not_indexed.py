"""#10122 — a Point's ``name`` is STORED but not lexically indexed (advisory pin).

THE DEFECT, measured on both lanes. The Point FULLTEXT index is created over
``content`` + ``search_keys`` (+ the verbatim ``quote``, #11682) only
(``tortoise/projection/__init__.py``::
``_FULLTEXT_INDEX_LABEL_FIELDS``), yet the write path ACCEPTS and STORES
``name`` on a Point: ``create_point("statement", "body", name="…")`` and
``update_point(pid, name="…")`` both succeed and the node holds ``n.name``.
That point is then invisible to the lexical leg — a ``run_fts_query`` for its
own exact name returns nothing. ``Event``/``Subject``/``Object`` DO index
``name``, so a Point is the one label where an ACCEPTED write mints a silently
un-findable record: the #5482 class (a write that reported success while
leaving the record unfindable by ``queryNodes``).

THE RULING recorded on the issue: do NOT add ``name`` to the index. That is a
RANKING change — it moves collection statistics and every Point's field length
— and it is gated on the #8486 measurement, which is postponed. Option A
instead, which is what landed: a WARN-NOT-BLOCK advisory on the Point write
path (the #1934 precedent for a declaration gap — it warns, never refuses).
So this file pins four things, and the reasons differ:

* the ADVISORY fires where the identifier is stored but not findable, and the
  write STILL LANDS (warn, never block);
* NO FALSE POSITIVE on the common shape — a name also carried by ``content``
  or by ``search_keys`` IS findable, so it must not warn;
* the advisory is POINT-gated and post-write: ``update_entity`` reaches every
  label (and ``name`` is indexed on Subject/Object/Event), and a missed write
  must not cry wolf;
* the GAP itself stays VISIBLE — the name-only point is absent from the
  FTS leg, pinned with a POSITIVE CONTROL, because an absence assertion alone
  also passes on a lane with no Point FTS index at all (the #5534
  blank-instrument trap: a pin that cannot fail certifies nothing). When the
  #8486-gated index change lands, this test reds on purpose and must be
  flipped DELIBERATELY — that is the point of keeping it.

Zero ranking effect is part of the ADVISORY's contract: it writes nothing and
moves no score, so an advisory firing (or not firing) changes neither the
index's fields nor its collection statistics.

⚠️ That is a statement about the advisory, NOT a promise that the index set is
frozen. **#11682 later widened it deliberately** — the Point FULLTEXT index now
carries the verbatim `quote`, which IS a ranking change: it moves collection
statistics (the field length and the corpus average), so a point whose own text
did not change can score differently once a peer gains a quote. The ranking
effect is NOT measured here; #8486 is where this family of changes is measured,
and the owner's ordering on this issue is what governs it — fixes first, that
batch afterwards. The widening is recorded in
`docs/architecture/STORAGE-ARCHITECTURE.md §12.1b`. The helper does no graph
read of its own — the one non-payload input is the
stored text the `update_point` door reads and hands over.

LANE NOTE. Module-level ``pytestmark = pytest.mark.embedded_only`` — the lane
this defect was measured on. The file is therefore routed to the URI-unset
carve-out job and registered in all three of its homes
(``config/ci-surfaces.yml`` `carve_out:`, ``tests/_embedded.py::
TEST_NO_REDIRECT_STEMS``, and the declaration pin in ``tests/test_markers.py``);
a ``core``-only registration would leave the manifest green and run the file in
no leg under a docker URI (the #8488 trap).
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tortoise.sdk import TortoiseSDK
from tortoise.search_engine import run_fts_query

pytestmark = pytest.mark.embedded_only

#: The SDK module that owns the write doors — the advisory's logger.
_SDK_LOGGER = "tortoise.sdk"
#: The issue id every advisory record carries, used to isolate advisory records
#: from the OTHER ``tortoise.sdk`` warnings a write can emit (the #3377 rename
#: deferral, for one) so a count assertion cannot be satisfied by the wrong one.
_MARK = "#10122"
#: A title shaped like the measured case: an identifier that belongs in the
#: indexed text, not only in ``name``.
_TITLE = "capstone-9664 write probe 2026-10-26"


@pytest.fixture
def sdk(tmp_path, force_sparse_tfidf):
    # The #10122 advisory is lexical: pin the embedder OFF (conftest's #2573
    # seam) so the write never pays a cold bge load or an HF fetch. The D14
    # lane has no provisioned HF cache; the blocked-download retry window is
    # long enough for the per-test embedded redislite server to disappear.
    s = TortoiseSDK(str(tmp_path / "10122.db"))
    try:
        yield s
    finally:
        s.close()


def _advisories(caplog) -> list[str]:
    """The #10122 advisory records emitted so far, as messages."""
    return [r.getMessage() for r in caplog.records
            if r.name == _SDK_LOGGER and _MARK in r.getMessage()]


# ── the advisory: fires, and never blocks ──────────────────────────────────

def test_create_point_with_unindexed_name_warns_and_still_lands(sdk, caplog):
    """The measured write. It must WARN (the identifier is stored and not
    findable) and it must still LAND — warn-not-block is #1934's recorded
    decision, and refusing this write would break every existing caller."""
    with caplog.at_level(logging.WARNING, logger=_SDK_LOGGER):
        created = sdk._create_point("statement", "the body says nothing else",
                                   name=_TITLE)

    advisories = _advisories(caplog)
    assert len(advisories) == 1, advisories
    message = advisories[0]
    assert "create_point" in message, message
    # It names the two places the identifier CAN go, and says why.
    assert "content" in message and "search_keys" in message, message
    assert "name" in message, message

    # WARN, NEVER BLOCK: the write landed and the node holds the name.
    point = sdk._get_point(created["id"])
    assert point.get("name") == _TITLE


def test_update_point_with_unindexed_name_warns(sdk, caplog):
    """The second door the issue measured (``update_point(pid, name=…)``)."""
    pid = sdk._create_point("statement", "the body says nothing else")["id"]
    caplog.clear()

    with caplog.at_level(logging.WARNING, logger=_SDK_LOGGER):
        sdk._update_point(pid, name=_TITLE)

    advisories = _advisories(caplog)
    assert len(advisories) == 1, advisories
    assert "update_point" in advisories[0], advisories[0]
    assert sdk._get_point(pid).get("name") == _TITLE


def test_update_entity_point_branch_warns(sdk, caplog):
    """The THIRD Point write seam. It writes with a live ``SET n += $p`` and
    does NOT pass through the projection's shared Point writer, so it needs the
    advisory at its own door — this pins that it has one."""
    pid = sdk._create_point("statement", "the body says nothing else")["id"]
    caplog.clear()

    with caplog.at_level(logging.WARNING, logger=_SDK_LOGGER):
        sdk.update_knowledge(pid, name=_TITLE)

    advisories = _advisories(caplog)
    assert len(advisories) == 1, advisories
    assert "update_entity" in advisories[0], advisories[0]
    assert sdk._get_point(pid).get("name") == _TITLE


# ── no false positives on the shapes that ARE findable ─────────────────────

def test_a_name_already_in_content_does_not_warn(sdk, caplog):
    """THE COMMON SHAPE. The title reaches the index through ``content``, so it
    is findable and there is nothing to advise — a warning here would be noise
    that hides a genuine one."""
    with caplog.at_level(logging.WARNING, logger=_SDK_LOGGER):
        created = sdk._create_point(
            "statement", f"the body does say {_TITLE} verbatim", name=_TITLE)

    assert _advisories(caplog) == []
    assert sdk._get_point(created["id"]).get("name") == _TITLE


def test_a_name_already_in_search_keys_does_not_warn(sdk, caplog):
    """The OTHER indexed field. ``search_keys`` is flattened to its stored
    string form BEFORE the coverage check, so a list-valued caller sees the
    same verdict as the graph does."""
    with caplog.at_level(logging.WARNING, logger=_SDK_LOGGER):
        created = sdk._create_point("statement", "the body says nothing else",
                                   name=_TITLE,
                                   search_keys=[_TITLE, "extra-alias"])

    assert _advisories(caplog) == []
    assert sdk._get_point(created["id"]).get("name") == _TITLE


def test_update_entity_on_a_non_point_does_not_warn(sdk, caplog):
    """``update_entity`` reaches EVERY label, and ``name`` IS indexed on
    Subject/Object/Event (``_FULLTEXT_INDEX_LABEL_FIELDS``). A label-blind
    advisory would warn on exactly the shape the index supports — so the check
    is POINT-gated, and this is the pin for that gate."""
    subject = sdk._create_subject("10122 subject")
    caplog.clear()

    with caplog.at_level(logging.WARNING, logger=_SDK_LOGGER):
        sdk.update_knowledge(subject["id"], name="10122 subject renamed")

    assert _advisories(caplog) == []


def test_update_entity_miss_does_not_warn(sdk, caplog):
    """A write that matched nothing stored no name — ``update_entity``'s own
    rule for its rename warning ("must not cry wolf"), applied to this one."""
    with caplog.at_level(logging.WARNING, logger=_SDK_LOGGER):
        sdk.update_knowledge("no-such-id-10122", name=_TITLE)

    assert _advisories(caplog) == []


# ── the defect itself, kept visible (with a positive control) ──────────────

def test_the_name_only_point_is_invisible_to_the_fts_leg(sdk):
    """THE GAP, unchanged by the advisory: ``name`` is stored, and a lexical
    query for it does NOT find the point.

    The POSITIVE CONTROL is load-bearing, not decoration. Asserting only the
    absence would also pass on a lane where no Point FTS index exists at all
    (#5534's blank instrument), certifying nothing — so the same title is
    written into ``content`` on a sibling point and MUST be found.
    """
    name_only = sdk._create_point("statement", "the body says nothing else",
                                 name=_TITLE)
    in_content = sdk._create_point("statement",
                                  f"the body carries {_TITLE} verbatim")

    hits = [pid for pid, _score in run_fts_query(
        sdk._get_proj().g, _TITLE, entity_type="point", limit=20)]

    # POSITIVE CONTROL: the index works, so the absence below means something.
    assert in_content["id"] in hits, (
        "the Point FTS leg found nothing even for a title carried by "
        "`content` — the index is absent/broken on this lane, so the "
        "negative half of this test would be vacuous")
    # THE DEFECT: the same title supplied only as `name` is not findable.
    assert name_only["id"] not in hits, (
        f"a Point named {_TITLE!r} is now findable by its OWN name — `name` "
        f"has been "
        "added to the Point fulltext index. That reverses the #10122 ruling "
        "(option A: a warn-not-block advisory, zero ranking effect) and needs "
        f"the #8486 measurement released first: flip this assertion "
        f"DELIBERATELY, together with the index change, not to make this "
        f"green. title={_TITLE!r}")


# ── review round 1: the token-level condition, and the two crying-wolf shapes ──

def test_scattered_name_tokens_in_content_do_not_warn(sdk, caplog):
    """A name whose tokens are SCATTERED through content is findable — SILENCE.

    #10122 review P2: the lexical leg answers with an OR-UNION of the query's
    tokens, so this shape is retrievable (measured: returned at score 1.33).
    The first implementation compared SUBSTRINGS, warned here, and its message
    asserted an absence that did not hold. The condition is DISJOINT token
    sets, nothing weaker.

    FAIL VALUE: revert the coverage test to a substring/whole-name comparison
    and this reds with the advisory present.
    """
    with caplog.at_level(logging.WARNING):
        created = sdk._create_point(
            "statement",
            "the probe was a write for capstone and 9664 rows, all four tokens",
            name="capstone-9664 write probe",
        )
    assert created.get("id"), "FIXTURE NOT REACHED: the point was not created"
    assert not _advisories(caplog), (
        "the name's tokens all appear in content, so a query for the name CAN "
        f"reach this point — no advisory belongs here: {[r.message for r in caplog.records]}")


def test_a_partial_token_overlap_does_not_warn(sdk, caplog):
    """Even ONE shared token is enough to reach the record — SILENCE.

    The advisory promises a MISS; anything short of disjoint sets only costs
    rank, which is not what it may claim. Same mutation as above.
    """
    with caplog.at_level(logging.WARNING):
        created = sdk._create_point(
            "statement", "the probe was a write for capstone",
            name="capstone-9664 write probe")
    assert created.get("id"), "FIXTURE NOT REACHED: the point was not created"
    assert not _advisories(caplog), (
        "one of the name's tokens IS in content, so the record is reachable: "
        f"{[r.message for r in caplog.records]}")


def test_a_prose_pair_does_not_silence_an_identifier_name(sdk, caplog):
    """#10203 round 12 (P2): the INDEXED half must be tokenised WRITE-side.

    ``content`` "sprint 2024 planning" is indexed as ``sprint`` / ``2024`` /
    ``planning`` — the write half of the #8933 identifier asymmetry
    (``point_identifier_aliases`` -> ``identifier_aliases(space_separated=
    False)``) deliberately refuses to mint a composite from a prose pair, so
    the index NEVER holds ``sprint2024``. The shared tokenizer's DEFAULT is the
    READ half, which mints exactly that, so the coverage test intersected a
    token no search can produce and this advisory fell SILENT about a name the
    point cannot be found by — the stored-but-unfindable case it exists for.

    FAIL VALUE: drop ``space_separated_identifiers=False`` from the
    ``indexed_tokens`` loop and this reds with ZERO advisories (the read-side
    ``sprint2024`` looks like coverage). The FTS probe below is a POSITIVE
    CONTROL, not decoration: it proves the composite really is absent from the
    index, so the advisory is OWED rather than assumed — and if the write path
    ever starts minting it, this test says so instead of pinning a stale
    premise.
    """
    with caplog.at_level(logging.WARNING):
        created = sdk._create_point("statement", "sprint 2024 planning",
                                   name="sprint2024")
    assert created.get("id"), "FIXTURE NOT REACHED: the point was not created"
    hits = [pid for pid, _score in run_fts_query(
        sdk._get_proj().g, "sprint2024", entity_type="point", limit=20)]
    assert created["id"] not in hits, (
        "a query for the composite FOUND the point — the write path now mints "
        "`sprint2024` from a prose pair, so silence would be CORRECT and this "
        "pin's premise (stored but un-findable) no longer holds")
    assert len(_advisories(caplog)) == 1, (
        "the name `sprint2024` is stored and genuinely un-findable — 'sprint "
        "2024' is two separate index terms, never the composite — so the "
        f"advisory is owed: {[r.message for r in caplog.records]}")


def test_update_point_miss_does_not_warn(sdk, caplog):
    """An update that matches nothing writes nothing, so it must not advise.

    #10122 review P3: `update_point("no-such-id", name=…)` returned `{}` and
    still warned, while `update_entity` gates its own door on the match.

    FAIL VALUE: drop the existence probe before the advisory and this reds.
    """
    with caplog.at_level(logging.WARNING):
        out = sdk._update_point("no-such-point-10122", name="capstone-9664 x")
    assert out == {}, f"FIXTURE NOT REACHED: expected a miss, got {out}"
    assert not _advisories(caplog), (
        "a miss writes nothing, so there is nothing to advise: "
        f"{[r.message for r in caplog.records]}")


def test_the_point_index_field_set_is_pinned():
    """#10122 Indicator 2: pin WHICH fields the Point index holds.

    Without this, adding any other field (a `title`) would red nothing, and
    adding `name` would only red the behavioural pin — this states the set the
    ruling depends on, so a future change has to face it explicitly.

    #11682 faced it and added `quote` DELIBERATELY — the point's verbatim
    source text, the field the issue makes part of the lexical surface. The
    ruling above is about `name` (an identifier the write path accepts but the
    index does not hold) and is untouched: `name` is still absent here, and the
    advisory is what keeps it honest. `quote` is not `name` — it is the
    original wording a query is phrased in, so indexing it is the correctness
    fix #11682 lands, and `sparse.POINT_INDEX_TEXT_FIELDS` keeps the BM25 and
    snapshot mirrors on the same set.

    ⛔ #15708 faced it AGAIN and added `_aliasText` DELIBERATELY. It is not a
    widening of what a query may match on a Point's OWN text — it is the alias
    MIRROR, the flat `derive_alias_text(aliases)` string `Object`/`Subject`
    already carry, so a point reached by a user-forced merge still answers to
    the name it had before. Empty on every point with no aliases, so the index
    text of every pre-#15708 point is byte-identical (asserted in
    `tests/test_11682_quote_indexed.py`, which walks this same tuple). The
    #10122 ruling is about `name` and remains satisfied: `name` is still absent.
    """
    from tortoise.projection import _FULLTEXT_INDEX_LABEL_FIELDS

    assert dict(_FULLTEXT_INDEX_LABEL_FIELDS)["Point"] == [
        "content", "search_keys", "quote", "_aliasText"], (
        "the Point fulltext field set changed — the #10122 ruling (option A: "
        "warn, do NOT index `name`) and the #8486 measurement gate both rest "
        "on this exact set; #11682 added `quote` and #15708 `_aliasText` on "
        "purpose")


def test_a_name_only_update_silenced_by_stored_content(sdk, caplog):
    """A name-only UPDATE must read the STORED text, not just its own payload.

    #10122 round-2 review P2: an update that carries only `name` supplies no
    indexed text at all, so a payload-only comparison fired on EVERY such
    update — while the sentence claimed something about the index it had not
    looked at (measured: stored content "the body mentions capstone heavily",
    `update_point(pid, name="capstone-9664")` warned, and the sentence was
    false). The door now reads the stored content + search_keys (+ the
    verbatim `quote`, an indexed field since #11682) — the text the index will
    hold after the write.

    FAIL VALUE: drop `stored_text=` from the update door and this reds.
    """
    created = sdk._create_point(
        "statement", "the body mentions capstone heavily, and 9664 too")
    pid = created["id"]
    with caplog.at_level(logging.WARNING):
        sdk._update_point(pid, name="capstone-9664")
    assert not _advisories(caplog), (
        "the STORED content already carries the name's tokens, so the record is "
        f"reachable by its name — no advisory belongs here: "
        f"{[r.message for r in caplog.records]}")


def test_a_name_only_update_silenced_by_the_stored_QUOTE(sdk, caplog):
    """The update door must read the stored ``quote`` too — the #11682 arm.

    ``quote`` joined the Point lexical field set in #11682, so the update door's
    verdict reads it alongside content/search_keys (``stored={"quote":
    _name_row[3]}``). Without that arm a name whose tokens live ONLY in the
    point's verbatim quote is called unfindable — a false advisory on a record
    the index can answer — and nothing reds, because the stored quote is not in
    the payload and the content arm sees nothing (#11706 review, round 3).

    FAIL VALUE: delete the ``"quote": _name_row[3]`` arm from the update door
    and this reds while the content-only test above stays green.
    """
    created = sdk._create_point(
        "statement", "an unrelated body about curtains",
        quote="capstone-9664 shipped on Tuesday")
    pid = created["id"]
    with caplog.at_level(logging.WARNING):
        sdk._update_point(pid, name="capstone-9664")
    assert not _advisories(caplog), (
        "the stored QUOTE carries the name's tokens and quote is indexed since "
        "#11682, so the record IS reachable by its name — no advisory belongs "
        f"here: {[r.message for r in caplog.records]}")


def test_a_name_only_update_on_a_point_without_its_tokens_still_warns(sdk, caplog):
    """The other direction: stored text that does NOT carry the name still warns.

    Without this, "always silent on an update" would pass the test above.

    FAIL VALUE: silence unconditionally on the update door and this reds.
    """
    created = sdk._create_point("statement", "an unrelated body about curtains")
    pid = created["id"]
    with caplog.at_level(logging.WARNING):
        sdk._update_point(pid, name="capstone-9664")
    assert len(_advisories(caplog)) == 1, (
        "the stored text carries none of the name's tokens, so the advisory is "
        f"correct here: {[r.message for r in caplog.records]}")


def test_an_identifier_shaped_name_with_no_tokens_still_warns(sdk, caplog):
    """`R&D`-shaped names ARE findable via the raw-literal fallback — so warn.

    #10122 round-3 review P2: the previous round silenced a name whose token
    list came out empty, on the reasoning that the query would "tokenize to
    nothing". Measured false: `build_or_query` falls back to the ESCAPED RAW
    literal (#1791), so `build_or_query("R&D") == "R&D"`, and a point whose
    content says "the brand R&D handles the audit" IS returned by
    `run_fts_query("R&D")` at 1.0. The advice would have been actionable and
    correct, so the advisory must speak.

    FAIL VALUE: restore the `if not name_tokens: return` guard and this reds.
    """
    with caplog.at_level(logging.WARNING):
        created = sdk._create_point("statement", "an unrelated body about curtains",
                                   name="R&D")
    assert created.get("id"), "FIXTURE NOT REACHED: the point was not created"
    assert len(_advisories(caplog)) == 1, (
        "an R&D-shaped name contributes no token to OUR list but the engine "
        "still matches the escaped raw literal, so the advisory is correct: "
        f"{[r.message for r in caplog.records]}")


def test_a_refused_update_does_not_warn(sdk, caplog):
    """The advisory must sit after EVERY refusal this door can raise from.

    #10122 round-3 review P3: a name-carrying update that then fails
    `validate_span` / the validity window / the draft→live status guard wrote
    nothing, yet advised — the crying-wolf class this whole change exists to
    avoid.

    FAIL VALUE: move the advisory back above the status guard and this reds.
    """
    created = sdk._create_point("statement", "an unrelated body about curtains")
    pid = created["id"]
    with caplog.at_level(logging.WARNING), pytest.raises(ValueError):
        sdk._update_point(pid, name="capstone-9664", status="retracted")
    assert not _advisories(caplog), (
        "the update was REFUSED, so nothing was written and there is nothing "
        f"to advise: {[r.message for r in caplog.records]}")


def test_an_update_that_replaces_the_covering_content_still_warns(sdk, caplog):
    """Per-FIELD: stored text counts only where the payload does not set it.

    #10122 round-4 review P2: with the stored text UNIONED in, this update was
    silent — although the name's tokens lived only in the content being
    overwritten, so after the write the name is exactly as unreachable as the
    issue describes. Measured before the fix: stored content "the capstone
    audit body mentions 9664", then
    `update_point(pid, name="capstone-9664", content="unrelated curtains")` →
    silent, with the tokens gone.

    FAIL VALUE: union the stored text unconditionally (the previous version)
    and this reds.
    """
    created = sdk._create_point(
        "statement", "the capstone audit body mentions 9664")
    pid = created["id"]
    with caplog.at_level(logging.WARNING):
        sdk._update_point(pid, name="capstone-9664",
                         content="unrelated curtains here")
    assert len(_advisories(caplog)) == 1, (
        "the update REPLACED the only text that carried the name's tokens, so "
        "after this write the name is unreachable — the advisory is correct "
        f"here: {[r.message for r in caplog.records]}")


def test_a_search_keys_replacement_also_counts_per_field(sdk, caplog):
    """The same rule for the other indexed field.

    FAIL VALUE: as above, unioned stored text reds this.
    """
    created = sdk._create_point("statement", "an audit body",
                               search_keys="capstone 9664")
    pid = created["id"]
    with caplog.at_level(logging.WARNING):
        sdk._update_point(pid, name="capstone-9664",
                         search_keys="unrelated alias")
    assert len(_advisories(caplog)) == 1, (
        "the replacement dropped the only aliases that carried the name: "
        f"{[r.message for r in caplog.records]}")
